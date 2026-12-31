import copy
from contextlib import ExitStack, contextmanager, nullcontext
import hashlib
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, TimeoutError as FutureTimeoutError, wait
import json
import logging
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
import unicodedata
from pathlib import Path
from types import SimpleNamespace

from bridge.features.endpoints.registry import codex_list_hosts
from bridge.app.lifecycle import private_json
from bridge.app.history_memory import history_memory
from bridge.resources import source_text
from bridge.diagnostics import gateway_metrics
from bridge.features.sessions.offline_delivery import (
    DeliveryBlocked, admit as admit_delivery, fingerprint as delivery_fingerprint, proof as delivery_proof,
    delivery_turn_id, outbox_waiting, require_intent,
)
from bridge.features.sessions.message_management import snapshot as management_snapshot, mutate as management_mutate, queue_version
from bridge.features.sessions import fork_source, history_search

from bridge.features.terminals.manager import TerminalManager
from bridge.features.sessions.side_chat import SideChats
from bridge.features.sessions import linux_permissions
from bridge.clients.codex.ipc import (DesktopIPC, IPCError, StreamCompatibilityError,
                                     KNOWN_STREAM_VERSIONS, SHARED_DESKTOP_UNAVAILABLE,
                                     validate_stream_version, validate_stream_state)
from bridge.clients.errors import DesktopTaskBusy, TaskStateUnavailable, TaskAuditIncomplete
from bridge.clients.codex.app_server import AppServerError, AppServerUnavailable
from bridge.clients.codex.desktop_runtime import SUPPORTED_PLATFORMS
from bridge.clients.codex.cli_session import CliSessions
from bridge.features.sessions.identity import same_cwd
from bridge.clients.desktop_app import DesktopApp
from bridge.clients.codex.transport import ipc_endpoint
from bridge.clients.codex.native_queue import read_native_queue
from bridge.features.sessions.model import (apply_patches, async_requests, attachment_prompt, computer_use_approval, context_usage, default_chat_title,
                                           items_array, merge_saved_message_times, merge_saved_turn_messages, native_request_response, normalize_request,
                                           normalize_state, ordered_turns, pending_requests, prepend_saved_process, question_replies, request_id, request_snapshot,
                                           user_display_text)
from bridge.features.sessions.store import (INDEXED_RESOURCE_STATUSES, HistoryIndexPending, HistoryRevisionChanged,
                                            HistorySegmentChanged, SessionStore, StoreMissing, StoreUnavailable,
                                            chat_title_fields, persisted_submission_ids)
from bridge.features.workspace.files import (artifact_paths, referenced_model_images, host_file_links,
                                             message_file_references, visualization_files, visualization_paths)
from bridge.features.workspace.visualize import identifier as visualization_id, read_source as read_visualization
from bridge.features.workspace.visualize_payload import read_request as visualization_read_request
from bridge.features.workspace.workspace import operate as workspace_operation
from bridge.clients.codex.catalog import Catalog, CatalogError, CatalogIdentityChanged, ModelStore, MODEL_REFRESH_SECONDS
from bridge.platforms.codex_daemon_env import DaemonEnvironmentUnavailable
from bridge.clients.codex.remote import AppHosts, RemoteStore, RemoteCatalog, RemoteUnavailable, ssh_read, ssh_download, payload, project_path_name, ssh_connection, retry_ssh
from bridge.features.sessions.create import (
    archive_thread, rename_thread, independent_directory, create_empty, fork_copy, fork_attached, open_in_desktop, open_project_in_desktop,
    CreationError, CreationUnavailable, ForkUnavailable, SideChatReceiptUnknown, project_directory,
    project_directory_listing, project_trust, apply_desktop_config,
)
from bridge.features.sessions.archive import ArchiveCommands
from bridge.features.sessions.deletion import DeleteCommands, deletion_scope, delete_native
from bridge.features.sessions.compaction import CompactCommands
from bridge.features.sessions.quota_continue import candidate as quota_candidate, CONTINUE_TEXT, quota_windows, scope_stamp, QuotaDeferred
from bridge.features.sessions.cli_release import ReleasedSessions
from bridge.features.sessions.cli_force import CliForce, maintenance_daemon_status
from bridge.features.sessions.cli_scope import CliScope
from bridge.features.sessions.cli_maintenance import CliMaintenance, CliTasksPending, maintenance_receipt
from bridge.features.sessions.organization_commands import OrganizationCommands
from bridge.features.sessions.organization import OrganizationNotSent
from bridge.features.sessions.pins import SessionPins
from bridge.features.sessions.question_skips import QuestionSkips
from bridge.features.sessions.organization import organization as native_organization
from bridge.features.sessions.projects import Projects, desktop_choices
from bridge.features.sessions.timeline import Timeline, process_row
from bridge.features.sessions.subagent_chat import SubagentChat
from bridge.features.sessions import sync as history_sync
from bridge.features.sessions.tool_images import TOOL_IMAGE_CACHE, public_turns
from bridge.features.accounts.account import Account
from bridge.features.accounts.accounts import Accounts, operation
from bridge.features.accounts.operation_gate import OperationGate
from bridge.features.accounts.draft_identity import codex_account_identity, draft_identity
from bridge.features.accounts.cli_access import CliAccess
from bridge.features.accounts.models import CODEX_EFFORTS, supports_codex_effort, valid_model_id
from bridge.features.sessions.goal import GoalRPC, GoalError, GoalUnavailable, GoalUnsupported, goal_activation, goal_identity, normalize_goal_result, normalize_ui_locale, goal_command_fingerprint, goal_state_confirms_command, native_goal_absent, normalize_goal, plan_goal_command, read_native_goal
from bridge.features.workspace.uploads import Uploads, image_type
from bridge.clients.codex.remote import upload_file


class SubmissionRejected(ValueError):
    """The request was rejected before any submission was recorded or sent."""


class QueueDispatchDeferred(ValueError):
    """The local preflight stopped a queued message before transport."""


class DispatchInputUnavailable(ValueError):
    """메시지에 필요한 첨부를 읽지 못해 원본 호출 전에 중단했다."""


ATTACHMENT_UNAVAILABLE = '첨부파일을 사용할 수 없습니다. 다시 업로드하세요.'
CHAT_RECONNECT_ERROR = 'Could not reconnect this chat to Codex. Try reconnecting this chat again.'
DESKTOP_SNAPSHOT_SCAN_INTERVAL = .5
RECENT_PROCESS_APPEND_ROWS = 20
RECENT_INITIAL_ITEMS = 40


def _same_rollout_history(previous, current):
    if previous is None or current is None:
        return False
    if previous == current:
        return True
    # 줄 추가만 허용한다. 편집으로 생성된 세그먼트나 잘린 파일은 다른 기록이다.
    return (len(previous) == len(current) == 5 and type(previous[0]) is type(current[0]) is int
            and previous[:2] == current[:2] and previous[2] < current[2])


def _turn_effort(state):
    # Compaction can set latestReasoningEffort to minimal. Match the settings
    # sent by _dispatch, including an explicit native default (null). WSL and
    # ephemeral side chats have their own next-turn settings and dispatchers.
    settings = state.get('latestThreadSettings') or {}
    if 'effort' in settings:
        return settings['effort']
    mode = (state.get('latestCollaborationMode') or {}).get('settings') or {}
    return mode.get('reasoning_effort', state.get('latestReasoningEffort'))


def _inherits_persistent(state):
    # A model-only write can retain either the native value or the next turn's mode.
    return 'persistent' in (state.get('latestReasoningEffort'), _turn_effort(state))


def _remember_started_turn(session, receipt):
    """새 작업과 마지막 메시지 편집 모두 시작 응답이 상태 갱신보다 빠를 수 있다."""
    if not isinstance(receipt, dict):
        return None
    turn = receipt.get('turn')
    if isinstance(turn, dict):
        started, status = delivery_turn_id(turn), turn.get('status')
    else:
        # 최상위 id는 작업이 아니라 요청 자체의 ID일 수 있다.
        started, status = receipt.get('turnId'), receipt.get('status')
    if not isinstance(started, str) or not started:
        return None
    if status == 'inProgress':
        with session.condition:
            session.queue_started_turn = started
    return started


class LiveSession:
    def __init__(self, thread_id, *, image_cache=None, question_skips=None):
        self.id = thread_id
        self.question_skips = question_skips
        self.queue_started_turn = None
        self.owner = None
        self.origin = "desktop"
        self.origin_verified = False
        self.runtime = "desktop"
        self.saved_cwd = None
        self.saved_provider = None
        self.attached_parent = None
        self.desktop_owner_probe = None
        self.native_attaching = False
        self.native_goal_supported = None
        self.native_goal_refresh_at = 0
        self.access = None
        self.discovering = False
        self.state = None
        self.history_state = None
        self.saved_view = None
        self.saved_view_limit = None
        self.saved_metadata = None
        self.recorded_context_usage = None
        self.context_usage_revision = None
        self.saved_title = None
        self.next_title_read = 0
        self.saved_file_changes = {}
        self.saved_image_calls = {}
        self.history_limit = 2
        self.sync_history_lock = threading.Lock()
        self.history_reads = {}
        self.pending_ranges = {}
        self.active_range = None
        self.short_range_lock = threading.Lock()
        self.history_locations = {}
        self.history_links = {}
        self.sync_recent_history_lock = threading.Lock()
        self.sync_live_process_lock = threading.Lock()
        self.timeline_lock = threading.Lock()
        self.recent_lock = threading.RLock()
        self.sync_history_revision = None
        self.sync_history_item_limit, self.sync_history_turn_limit = 40, 2
        self.sync_history_target = None
        self.sync_recent_item_limit = RECENT_INITIAL_ITEMS
        self.sync_live_window = None
        self.sync_recent_process_window = None
        self.timeline_limit = 40
        self.timeline_source = None
        self.timeline_source_limit = None
        self.recent_source = None
        self.revision = None
        self.sequence = 0
        self.watch_epoch = uuid.uuid4().hex
        self.watch_revision = 0
        self._watched_state = None
        self.connected = False
        self.connecting = False
        self.owner_probe_inflight = False
        self.owner_probe_sequence = 0
        self.owner_probe_epoch = None
        self.activating = False
        self.last_activation = None
        self.retry_at = 0
        self.connection_epoch = 0
        self.desktop_recovery_until = 0
        self.history_retry_at = 0
        self.history_refreshing = False
        self.history_receipt_key = None
        self.history_receipt_attempts = 0
        self.history_time_key = None
        self.history_time_attempts = 0
        self.error = None
        self.cli_recovery = None
        self.rebuild_recommended = False
        self.desktop_restart_recommended = False
        self.desktop_stream_error = None
        self.desktop_stream_version = None
        self.desktop_snapshot_check = None
        self.desktop_snapshot_scan = None
        self.desktop_snapshot_pending = False
        self.desktop_snapshot_retry = None
        self.desktop_snapshot_attempt = None
        self.desktop_saved_tail_probe = None
        self.desktop_saved_image_evidence = None
        self.viewers = 0
        self.watched = False
        self.notification_probe_until = 0
        self.notification_connecting = False
        self.activity_only = False
        self.touched = time.monotonic()
        self.sidebar_touched = None
        self.condition = threading.Condition(threading.RLock())
        self.attach_lock = threading.Lock()
        self.activation_lock = threading.Lock()
        self.action_lock = threading.RLock()
        self.approval_claims = set()
        self.approval_snapshot_sequence = 0
        self.timeline = Timeline()
        self.tool_image_cache = image_cache if image_cache is not None else TOOL_IMAGE_CACHE
        self.timeline.image_cache = self.tool_image_cache
        self.sync_timeline = Timeline(self.tool_image_cache, track_changes=False)
        self.history_timeline = Timeline(self.tool_image_cache, track_changes=False)
        self.last_timeline_sync = False
        self.tool_images = {}
        self.tool_images_sequence = -1

    def changed(self, *, watch=False):
        self.sequence += 1
        self.history_locations = {}
        if self.history_links and next(iter(self.history_links.values()))[0] != self.history_owner():
            self.history_links = {}
        if watch or self.state is not self._watched_state:
            self._watched_state = self.state
            self.watch_revision += 1
        self.timeline_source = None
        self.recent_source = None
        self.condition.notify_all()

    def history_owner(self):
        return self.connected, self.owner, self.connection_epoch, self.runtime

    def range_progress(self):
        with self.condition:
            scan = self.active_range
            if scan and scan.owner == self.history_owner():
                return scan.ticket, scan.blocks

    def range_advanced(self):
        with self.condition:
            if self.active_range:
                self.active_range.blocks += 1

    def queue_idle(self):
        """호출자는 condition을 보유한다. 직전 시작 응답보다 오래된 idle은 무시한다."""
        state = self.state or {}
        if not self.connected or (state.get('threadRuntimeStatus') or {}).get('type') != 'idle':
            return False
        turns = ordered_turns(state)
        if turns and turns[-1].get('status') == 'inProgress':
            return False
        if self.queue_started_turn:
            for turn in reversed(turns):
                if delivery_turn_id(turn) == self.queue_started_turn:
                    if turn.get('status') in ('completed', 'failed', 'interrupted', 'cancelled', 'aborted'):
                        self.queue_started_turn = None
                    break
        return not self.queue_started_turn

    def watch_state(self):
        with self.condition:
            source = self.state if self.connected else self.history_state or self.state
            source = source or {}
            provider = source.get('modelProvider') or self.saved_provider
            control = (self.watch_epoch, self.watch_revision, self.connected, self.connecting, self.activating,
                       self.error, self.rebuild_recommended, self.desktop_restart_recommended, self.runtime,
                       self.saved_title, self.access, self.cli_recovery, context_usage(source))
            return provider, control

    def observe_saved_title(self, metadata):
        title = metadata.get('name') or metadata.get('title')
        if not isinstance(title, str) or not title.strip() or metadata.get('titleIsDefault') is True:
            return
        # A list refresh only observes display metadata. Native state handling
        # must not make the whole chat list wait for this optional title update.
        if not self.condition.acquire(blocking=False):
            return
        try:
            if title != self.saved_title:
                self.saved_title = title
                source = (self.state if self.connected else self.history_state or self.state) or {}
                if default_chat_title(source):
                    self.changed()
        finally:
            self.condition.release()

    def timeline_view(self, conversation=False, *, sync_history=False):
        # Presentation only. Actions still call view() against current state.
        with self.condition:
            anchor = self.timeline.source_anchor
            # 상태 변경은 changed()에서 캐시를 지운다. 같은 읽기 위치와 범위의
            # 폴링은 원본 기록을 다시 훑지 않고 기존 표시 결과를 사용한다.
            if self.timeline_source is not None and self.timeline_source_limit == (self.timeline_limit, conversation, sync_history):
                return dict(self.timeline_source)
            snapshot = copy.copy(self)
        source = snapshot.state if snapshot.connected else snapshot.history_state or snapshot.state
        limit = snapshot.timeline_limit
        # Preserve the actual loaded anchor across appends.
        if anchor is not None:
            after, found = 0, False
            for turn in ordered_turns(source or {}):
                occurrences = {}
                calls = set()
                for item in items_array(turn.get('items')):
                    kind = item.get('type', 'unknown')
                    if kind == 'strictReviewNotice':
                        continue
                    if kind in ('function_call_output', 'custom_tool_call_output') and item.get('call_id') in calls:
                        continue
                    if kind in ('function_call', 'custom_tool_call'):
                        calls.add(item.get('call_id', item.get('id')))
                    key = ((turn.get('turnId'), item.get('call_id', item.get('id')), 'storedToolEvent')
                           if kind in ('function_call', 'custom_tool_call') else
                           (turn.get('turnId'), item.get('id'), kind))
                    ordinal = occurrences.get(key, 0)
                    occurrences[key] = ordinal + 1
                    found = found or key + (ordinal,) == anchor
                    after += int(found)
            if found:
                limit = max(limit, after)
        view = snapshot._project_view(item_limit=None if conversation else limit,
                                      process_bodies=not conversation, include_file_diffs=True,
                                      sync_history=sync_history)
        with self.condition:
            if self.sequence == snapshot.sequence:
                self._remember_view_images(snapshot)
                if self.timeline_limit == snapshot.timeline_limit:
                    self.timeline_limit = limit
                    self.timeline_source = view
                    self.timeline_source_limit = (limit, conversation, sync_history)
        return dict(view)

    @staticmethod
    def _recent_state(state):
        if not state:
            return state, False
        turns = ordered_turns(state)
        primary_types = ('userMessage', 'steeringUserMessage', 'agentMessage', 'assistantMessage', 'hookPrompt')
        primary_count = 0
        first = len(turns)
        while first and primary_count < 20:
            first -= 1
            primary_count += sum(item.get('type') in primary_types and item.get('phase') != 'commentary'
                                 for item in items_array(turns[first].get('items')))
        if not first or any(not turn.get('turnId') for turn in turns[first:]):
            return state, False
        # Keep the entire oldest visible turn so process grouping and native
        # cursor identities agree with the separately loaded history index.
        compact = {**state, 'turns': turns[first:]}
        history = compact.pop('turnHistory', {}).get('history', {})
        if 'isComplete' in history:
            compact['turnsPagination'] = {**state.get('turnsPagination', {}), 'hasLoadedOldest': history['isComplete']}
        return compact, True

    def recent_view(self):
        with self.condition:
            if self.recent_source is not None:
                return dict(self.recent_source)
            snapshot = copy.copy(self)
        native, history, saved = snapshot.state, snapshot.history_state, snapshot.saved_view
        snapshot.state, live_cut = self._recent_state(native)
        snapshot.history_state, saved_cut = self._recent_state(history)
        if saved_cut:
            snapshot.saved_view = normalize_state(snapshot.history_state, False, image_cache=self.tool_image_cache,
                                                  process_bodies=False)
        result = snapshot._project_view(item_limit=None, process_bodies=False, include_file_diffs=True, sync_history=True,
                                        request_source=native if live_cut and snapshot.connected else None)
        if (live_cut or saved_cut) and sum(
                history_sync.primary(message) and not process_row(message)
                for turn in result['turns'] for message in turn['messages']) < 20:
            # Unusual raw rows may normalize away. Retain the full source when
            # the bounded window cannot supply the standard recent page.
            snapshot.state, snapshot.history_state, snapshot.saved_view = native, history, saved
            result = snapshot._project_view(item_limit=None, process_bodies=False, include_file_diffs=True, sync_history=True)
        elif live_cut or saved_cut:
            result['historyWindowMore'] = True
        with self.condition:
            if self.sequence == snapshot.sequence:
                self.recent_source = result
                self._remember_view_images(snapshot)
        return result

    def set_history(self, state, *, accept=None, revision=None):
        with self.condition:
            limit = self.timeline_limit
        # Keep preview evidence, never an eagerly expanded second copy of the activity window.
        saved_view = normalize_state(state, False, item_limit=limit, process_bodies=False, saved_previews=True)
        saved_image_calls = {}
        if saved_view.get('id') == self.id:
            for turn in saved_view['turns']:
                for message in turn['messages']:
                    if message.get('computerUse') and message.get('id'):
                        key = (turn['id'], message['id'])
                        saved_image_calls[key] = None if key in saved_image_calls else message.get('attachments')
        # Complete native patch evidence is retained by the saved reader even
        # when its messages are outside the current presentation window.
        saved_turns = ordered_turns(state)
        saved_file_changes = {
            turn.get('turnId'): (turn['_nativeFileChanges'], turn.get('_nativeFileChangesBasis', 'recorded'))
            for turn in saved_turns if turn.get('status') == 'completed' and turn.get('_nativeFileChanges')}
        for turn in saved_view['turns']:
            if turn.get('status') == 'completed' and turn.get('fileChanges'):
                saved_file_changes.setdefault(turn['id'], (turn['fileChanges'], turn.get('fileChangesBasis', 'recorded')))
        with self.condition:
            if accept is not None and not accept(saved_view):
                return False
            revision = state.get('_historyRevision', revision)
            if (self.connected and (self.saved_file_changes or self.saved_image_calls)
                    and _same_rollout_history(self.sync_history_revision, revision)):
                # 좁은 저장본에서 빠진 근거는 현재 화면에 있는 완료 턴에 한해 유지한다.
                complete_turns = {turn.get('turnId'): turn for turn in saved_turns if turn.get('_itemsComplete') is not False}
                loaded_calls = {(turn['id'], message.get('id')) for turn in saved_view['turns']
                                for message in turn['messages'] if message.get('kind') in ('mcpToolCall', 'dynamicToolCall')}
                native_recent, _ = self._recent_state(self.state)
                for turn in ordered_turns(native_recent or {}):
                    identifier = turn.get('turnId')
                    if turn.get('status') != 'completed':
                        continue
                    if (not saved_view['historyComplete'] and identifier not in complete_turns
                            and identifier in self.saved_file_changes):
                        saved_file_changes.setdefault(identifier, self.saved_file_changes[identifier])
                    image_calls = {(identifier, item.get('id')) for item in items_array(turn.get('items'))
                                   if item.get('type') in ('mcpToolCall', 'dynamicToolCall')}
                    missing_calls = (image_calls & self.saved_image_calls.keys()) - loaded_calls
                    if saved_view['historyComplete'] and identifier not in complete_turns:
                        continue
                    if missing_calls and identifier in complete_turns:
                        # 원본에 있는 호출도 항목 제한으로 저장 투영에서 빠질 수 있다.
                        # 완전한 원본에서 지워졌거나 호출 ID가 모호해진 경우에는 버린다.
                        counts = {}
                        for item in items_array(complete_turns[identifier].get('items')):
                            if item.get('type') in ('mcpToolCall', 'dynamicToolCall', 'function_call', 'custom_tool_call'):
                                key = identifier, item.get('call_id', item.get('id'))
                                counts[key] = counts.get(key, 0) + 1
                        missing_calls = {key for key in missing_calls if counts.get(key) == 1}
                    for key in missing_calls:
                        saved_image_calls.setdefault(key, self.saved_image_calls[key])
            first_read = self.saved_view is None
            self.history_state, self.saved_view = state, saved_view
            self.saved_view_limit = limit
            self.sync_history_revision = revision
            self.saved_metadata = state.get('_historyMetadata') or saved_view
            self.saved_image_calls, self.saved_file_changes = saved_image_calls, saved_file_changes
            # The first clock lookup may read a complete, empty rollout. Keep
            # it for offline use without invalidating a populated live view.
            if not (first_read and not saved_turns and saved_view['historyComplete']
                    and not saved_view.get('contextUsage') and self.connected
                    and self.state and ordered_turns(self.state)):
                self.changed()
            return True

    def release_idle_views(self):
        # Preserve the most recently served projection for a quick reopen. The
        # other projection and old incremental versions can be rebuilt locally.
        if not self.timeline_lock.acquire(blocking=False):
            return
        try:
            if self.recent_lock.acquire(blocking=False):
                try:
                    self._release_idle_views()
                finally:
                    self.recent_lock.release()
        finally:
            self.timeline_lock.release()

    def _release_idle_views(self):
        with self.condition:
            if (time.monotonic() - self.touched <= 300 or self.viewers or self.watched
                    or self.runtime != 'desktop' or self.origin != 'desktop'
                    or self.history_refreshing or self.sync_history_lock.locked() or self.history_reads
                    or self.sync_recent_history_lock.locked() or self.sync_live_process_lock.locked()
                    or self.connecting or self.activating or self.discovering or self.native_attaching
                    or self.notification_connecting or self.owner_probe_inflight or self.approval_claims):
                return
            current, other = ((self.sync_timeline, self.timeline) if self.last_timeline_sync
                              else (self.timeline, self.sync_timeline))
            if other.sequence == -1 and self.history_timeline.sequence == -1 and len(current.versions) <= 1:
                return
            state = self.state or {}
            if ((state.get('threadRuntimeStatus') or {}).get('type') != 'idle'
                    or (state.get('threadGoal') or state.get('goal') or {}).get('status') == 'active'
                    or state.get('requests') or any(turn.get('status') == 'inProgress' for turn in ordered_turns(state))
                    or self.pending_requests()):
                return
            if other.sequence != -1:
                if self.last_timeline_sync:
                    self.timeline = Timeline(self.tool_image_cache)
                else:
                    self.sync_timeline = Timeline(self.tool_image_cache, track_changes=False)
                    self.recent_source = None
            if self.history_timeline.sequence != -1:
                self.history_timeline = Timeline(self.tool_image_cache, track_changes=False)
            # An old incremental client receives the usual reset page.
            # Current cursors, rows, details and epoch remain valid.
            while len(current.versions) > 1:
                current.versions.popitem(last=False)

    def pending_requests(self):
        if self.runtime == 'cli-observer':
            return (self.state or {}).get('notificationRequests', [])
        requests = pending_requests(self.state or {})
        return self.question_skips.project(self.id, requests) if self.question_skips else requests

    def view(self, *, item_limit=None, process_bodies=True, include_file_diffs=False, sync_history=False):
        with self.condition:
            snapshot = copy.copy(self)
        result = snapshot._project_view(item_limit=item_limit, process_bodies=process_bodies,
                                        include_file_diffs=include_file_diffs, sync_history=sync_history)
        with self.condition:
            self._remember_view_images(snapshot)
        return result

    def _remember_view_images(self, snapshot):
        if self.sequence == snapshot.sequence:
            # 같은 상태에서 완료된 좁은 조회는 이미 반환한 과거 이미지의 근거를 지우지 않는다.
            if self.tool_images_sequence == snapshot.sequence:
                self.tool_images.update(snapshot.tool_images)
            else:
                self.tool_images = snapshot.tool_images
                self.tool_images_sequence = snapshot.sequence

    def _project_view(self, *, item_limit, process_bodies, include_file_diffs, sync_history, request_source=None):
        source = (self.state if self.connected else self.history_state or self.state) or {"id": self.id}
        result = normalize_state(source, self.connected,
                                 image_cache=self.tool_image_cache, item_limit=item_limit, process_bodies=process_bodies,
                                 saved_image_calls=self.saved_image_calls if source.get('id', source.get('sessionId')) == self.id else None)
        if self.connected:
            result['effort'] = _turn_effort(source)
        if result['titleIsDefault'] and self.saved_title:
            result.update(chat_title_fields(self.saved_title))
        if request_source is not None:
            # Pending questions and approval item IDs can refer to turns
            # older than the visible page. Keep the original control scope.
            result['requests'] = pending_requests(request_source)
        if self.question_skips:
            result['requests'] = self.question_skips.project(self.id, result['requests'])
        if not self.connected:
            # Persisted history never grants authority to answer a request.
            result['requests'] = []
            result['status'] = 'notLoaded'
        if self.runtime == 'cli' and self.connected:
            result['permissionMode'] = linux_permissions.current_mode(self.state)
        for turn in result['turns']:
            saved_changes = self.saved_file_changes.get(turn['id'])
            if turn.get('status') == 'completed' and not turn.get('fileChanges') and saved_changes:
                turn['fileChanges'], turn['fileChangesBasis'] = saved_changes
        usage = result['contextUsage']
        if self.connected and self.recorded_context_usage and (usage is None or usage['cached']):
            result['contextUsage'] = dict(self.recorded_context_usage)
        elif usage is None:
            saved_usage = (self.saved_view or {}).get('contextUsage') or self.recorded_context_usage
            if saved_usage:
                result['contextUsage'] = {**saved_usage, 'cached': True}
        if self.saved_view:
            if self.connected and result.get('id') == self.id:
                merge_saved_message_times(result, self.saved_metadata or self.saved_view)
            saved_labels = {turn['id']: turn for turn in (self.saved_metadata or self.saved_view)['turns']
                            if turn.get('status') != 'inProgress' or (turn.get('_recordedReplyLabel') or {}).get('model')}
            for turn in result['turns']:
                saved = saved_labels.get(turn['id'])
                label_known = (self.history_state or {}).get('historyReadSource') not in ('native-index', 'native-index-retained') or saved and saved.get('model')
                if saved is not None:
                    # Indexed rollouts can recover historical labels independently
                    # of the metadata used by earlier clients' body versions.
                    recorded = saved.get('_recordedReplyLabel') or {}
                    if self.runtime != 'cli' or recorded.get('model'):
                        turn['_recordedReplyLabel'] = recorded
                if saved is not None and label_known and (self.runtime != 'cli' or saved.get('model')):
                    # Desktop history hydration can substitute today's model.
                    # Recorded turn_context is authoritative for past replies.
                    # Only native CLI per-turn fields can fill an unknown label.
                    turn['model'], turn['effort'] = saved.get('model'), saved.get('effort')
        # Native paginated snapshots only contain the loaded tail. Keep the
        # saved prefix in the presentation, never in the IPC patch base.
        saved_prefix = self.saved_view
        if sync_history and self.connected and self.history_state and (not result['historyComplete']
                or any(turn.get('itemsComplete') is False for turn in result['turns'])):
            saved_prefix = normalize_state(self.history_state, False, image_cache=self.tool_image_cache, process_bodies=process_bodies)
            prepend_saved_process(result['turns'], saved_prefix['turns'])
        if saved_prefix and (not result['historyComplete'] or self.origin in ('cli', 'ide') and self.runtime == 'desktop'):
            saved = saved_prefix['turns']
            turns = result['turns']
            first = next((i for i, turn in enumerate(saved) if turns and turn['id'] == turns[0]['id']), None)
            if not turns or first is not None:
                if process_bodies and saved_prefix is self.saved_view and self.history_state and (not turns or first):
                    # Public full views cannot expose private deferred sources from the saved prefix.
                    saved = normalize_state(self.history_state, False, item_limit=self.saved_view_limit)['turns']
                result['turns'] = saved[:first] + turns if turns else saved
                result['historyComplete'] = saved_prefix['historyComplete']
        result["savedHistoryMore"] = bool(self.saved_view and not result["historyComplete"] and not self.saved_view["historyComplete"])
        result["sequence"] = self.sequence
        result["connectionError"] = self.error
        result['attachedParent'] = self.attached_parent
        result["rebuildRecommended"] = self.rebuild_recommended and not self.connected
        result["desktopRestartRecommended"] = self.desktop_restart_recommended and not self.connected
        result["connecting"] = self.connecting
        result['capabilities'] = {'compact': self.connected and result['status'] == 'idle' and not result['requests']}
        result["activating"] = self.activating
        result["loadingHistory"] = self.state is None and self.history_state is None
        if self.access is not None:
            result["access"] = dict(self.access)
        if self.cli_recovery is not None:
            result['cliRecovery'] = dict(self.cli_recovery)
            if self.cli_recovery.get('reason') == 'modelProviderMismatch' and 'access' in result:
                result['access'].update(readOnly=True, canSend=False)
        self.tool_images = {
            attachment['desktopId']: dict(attachment)
            for turn in result['turns'] for message in turn['messages']
            for attachment in message.get('attachments') or []
            if attachment.get('type') == 'toolImage' and attachment.get('desktopId')
        }
        self.tool_images_sequence = self.sequence
        # Base64 stays in the private index; state, polls and SSE carry ids only.
        result['turns'] = public_turns(result['turns'], include_file_diffs=include_file_diffs)
        return result

    def tool_image(self, image_id):
        with self.condition:
            if self.tool_images_sequence == self.sequence:
                return self.tool_images.get(image_id)
        self.view()
        with self.condition:
            if self.tool_images_sequence == self.sequence:
                return self.tool_images.get(image_id)


def _runtime_scope(host):
    return {'isolated_home': True} if host.startswith('codex:') else {}


class Bridge:
    def observation_enabled(self):
        return True

    def __init__(self, codex_home, data_dir, host="local", alias=None, ipc_path=None, codex_bin=None, goal_rpc=None, owner_goal=None, cli_sessions=None, entry_label=None, owner_guard=None, observation_enabled=None):
        self.host = host
        if observation_enabled is not None:
            self.observation_enabled = observation_enabled
        self.entry_label = entry_label
        self.owner_guard = owner_guard
        self.entry_gate = OperationGate() if host.startswith('codex:') else None
        self.codex_home = Path(codex_home)
        self._draft_remote_lock = threading.Lock()
        self._draft_remote_cache = {}
        self._draft_remote_pending = set()
        self.data_dir = Path(data_dir)
        self.session_pins = SessionPins(data_dir, host + ":" + str(self.codex_home))
        self.question_skips = QuestionSkips(data_dir, host + ":" + str(self.codex_home.resolve()), private_json)
        self.archive_commands = ArchiveCommands(data_dir)
        self.delete_commands = DeleteCommands(data_dir, private_json)
        self.compact_commands = CompactCommands(data_dir, private_json)
        self.released_cli = ReleasedSessions(data_dir, private_json)
        self.cli_maintenance = CliMaintenance()
        self.cli_force = CliForce(self, private_json)
        self.cli_scope = CliScope(self, private_json)
        self.organization_commands = OrganizationCommands(data_dir, private_json)
        self.hosts = AppHosts(codex_home)
        self.directory_projects = Projects(data_dir)
        if host == 'local':
            from bridge.features.endpoints.registry import Entries
            self.entries = Entries(data_dir, codex_home, local_factory=lambda row, directory:
                self._local_entry(row, directory, codex_bin))
        else:
            self.entries = None
        self.remote_bridges = {}
        self.host_errors = []
        self.listed = set()
        self.activity_following = False
        self.notification_cursor = 0
        self.notification_client_id = None
        self.notification_dirty = set()
        self.cli_notifications = {}
        from bridge.features.notifications.cli import CliWaits
        self.cli_notification_waits = CliWaits(data_dir, private_json)
        self.notification_boundary = set()
        self.notification_event = threading.Event()
        self.notification_slots = threading.BoundedSemaphore(4)
        self.store = RemoteStore(alias) if alias else SessionStore(codex_home, compact_history=True,
                                                                  read_stats=history_memory.record)
        self.catalog_reader = RemoteCatalog(alias) if alias else Catalog(codex_home, codex_bin,
            observation_enabled=lambda: self.observation_enabled())
        self.terminals = TerminalManager()
        self.uploads = Uploads(data_dir, (lambda *args: upload_file(alias, *args)) if alias else None)
        executable_getter = (lambda: self.catalog_reader.executable) if self.local else None
        self.account = Account(codex_home, data_dir, codex_bin, executable_getter=executable_getter) if self.local else None
        self.accounts = Accounts(self) if self.local else None
        self.cli_access = CliAccess(self) if host == "local" else None
        self.wsl_accounts = None
        if host == 'local' and sys.platform == 'win32':
            from bridge.features.accounts.wsl_accounts import WslAccounts
            self.wsl_accounts = WslAccounts(self)
        self.goal = goal_rpc or (GoalRPC(codex_home, codex_bin, executable_getter=executable_getter, **_runtime_scope(host)) if self.local else None)
        self.owner_goal = owner_goal
        self.goal_transport = 'owner' if owner_goal else 'sidecar'
        self._open_desktop = open_in_desktop
        self.live = {}
        self.origins = {}
        self.cli_sessions = cli_sessions or CliSessions(self.codex_home, self._cli_state, self._cli_disconnected,
            cli=codex_bin or 'codex', alias=alias, allow_installed_runtime=self.local, clear_sqlite_home=host.startswith('codex:'))
        self.lock = threading.RLock()
        self.reconnect_pending = {}
        self.ipc = DesktopIPC(ipc_path or ipc_endpoint(codex_home), self._event, self._disconnected,
                              codex_home=codex_home if host == 'local' and not ipc_path else None)
        self.agent_chats = SubagentChat(self.store, self.data_dir, self._agent_connection, private_json)
        self.side_chats = SideChats(codex_bin, self.codex_home, self.data_dir, self.native_host,
                                   executable_getter=executable_getter, **_runtime_scope(host))
        self.closed = threading.Event()
        self.native_model_store = ModelStore(self.data_dir)
        self.native_model_lock = threading.Lock()
        self.native_model_reads = {}
        self.native_model_timers = {}
        self.native_model_refreshing = set()
        Path(data_dir).mkdir(parents=True, exist_ok=True, mode=0o700)
        self.ledger_path = Path(data_dir) / "submissions.json"
        self.submit_lock = threading.Lock()
        self.create_lock = threading.Lock()
        self.message_lock = threading.RLock()
        self.actions_path = self.data_dir / 'message-actions.json'
        self.message_actions = json.loads(self.actions_path.read_text(encoding='utf-8')) if self.actions_path.exists() else {}
        self.creations_path = self.data_dir / 'creations.json'
        self.creations = json.loads(self.creations_path.read_text(encoding='utf-8')) if self.creations_path.exists() else {}
        self.submissions = json.loads(self.ledger_path.read_text(encoding='utf-8')) if self.ledger_path.exists() else {}
        self.goal_commands_path = self.data_dir / 'goal-commands.json'
        self.goal_commands = json.loads(self.goal_commands_path.read_text(encoding='utf-8')) if self.goal_commands_path.exists() else {}
        self.goal_lock = threading.RLock()
        for command in self.goal_commands.values():
            if command.get('state') in ('pending', 'sent'):
                command['state'] = 'unknown'

        for key, value in self.submissions.items():
            self._remember_accepted_answer(key, value)
            if value.get("status") == "queued":
                self.live.setdefault(key.split(":")[0], LiveSession(key.split(":")[0], question_skips=self.question_skips))
        if alias and isinstance(self.cli_sessions, CliSessions):
            from bridge.clients.codex.remote import ssh_cli_probe
            self.cli_scope.target = SimpleNamespace(
                control=self.cli_sessions.lifecycle, label=self.entry_label or self.host,
                enabled=self.observation_enabled, guard=lambda: self.accounts.gate if self.accounts else self.message_lock,
                saved=lambda sid, home: self.cli_sessions.store.call('get', {'thread_id': sid}, home=home),
                probe=lambda value: ssh_cli_probe(alias, value), impact=self._target_cli_impact,
                pending=self._target_cli_pending, cancel_queued=self._target_cli_cancel_queued,
                released=self._target_cli_released)
        threading.Thread(target=self._maintain, daemon=True).start()
        threading.Thread(target=self._upload_gc, daemon=True).start()

    def _local_entry(self, row, directory, codex_bin):
        target = Bridge(row['home'], directory, host=row['id'], entry_label=row['label'],
                        codex_bin=codex_bin, owner_guard=lambda sid: self.entries.check_ipc_scope(row['id'], sid, self.store),
                        observation_enabled=lambda: self.entries.enabled(row['id']))
        target.accounts.monitor.notification_data_dir = self.data_dir
        if self.accounts.monitor.worker is not None:
            target.accounts.monitor.start()
        return target

    def account_target(self, entry='desktop'):
        if entry in ('desktop', 'local'):
            return self
        if not isinstance(entry, str) or not entry.startswith('codex:') or self.entries is None:
            raise ValueError('이 포털은 로컬 계정 관리를 지원하지 않습니다.')
        return self.entries.get(entry, management=True)

    def accounts_control(self, value):
        value = dict(value)
        target = self.account_target(value.pop('entry', 'desktop'))
        with target.entry_gate if target.entry_gate is not None else nullcontext():
            if target.closed.is_set():
                raise ValueError('Codex 입구가 폐쇄되었습니다')
            return target.accounts.control(value)

    @property
    def local(self):
        return self.host == 'local' or self.host.startswith('codex:')

    @property
    def native_host(self):
        return 'local' if self.local else self.host

    @property
    def host_label(self):
        return getattr(self, 'entry_label', None) or ('이 컴퓨터' if self.host == 'local' else
            self.hosts.hosts().get(self.host, {}).get('displayName', self.host))

    def cli_access_control(self, value):
        """Local desktop control; credential mutations stay off the web route."""
        if not isinstance(value, dict):
            raise ValueError("CLI 액세스 요청이 잘못되었습니다.")
        if value.get('action') != 'wslAccounts':
            return self.cli_access.control(value)
        manager = self.wsl_accounts
        if manager is None:
            raise ValueError('이 게이트웨이는 지원하지 않습니다 WSL 계정')
        operation = value.get('operation')
        if operation == 'environments':
            if set(value) != {'action', 'operation', 'provider'}:
                raise ValueError('WSL 환경 쿼리 매개변수가 잘못되었습니다.')
            return manager.environments(value['provider'])
        request = {key: item for key, item in value.items() if key not in ('action', 'operation')}
        request['action'] = 'read' if operation == 'list' else operation
        return manager.change(request, desktop=True)

    def wsl_account_sources(self, provider):
        from bridge.features.accounts.wsl_account_sources import sources
        return sources(self, provider)

    def wsl_account_import(self, provider, value):
        from bridge.features.accounts.wsl_account_sources import import_api
        return import_api(self, provider, value)

    def wsl_account_guard(self, provider, row, *, read_only=False, release_idle=False):
        from bridge.features.accounts.wsl_account_guard import account_guard
        return account_guard(self, provider, row, read_only=read_only, release_idle=release_idle)

    def _goal_runtime_available(self):
        if not self.local:
            return False
        if self.owner_goal is not None:
            return True
        executable = getattr(self.goal, "executable", None)
        return bool(executable and Path(executable).is_file())

    def _session_goal_available(self, session):
        with session.condition:
            native = session.connected and session.runtime == 'cli'
            known = session.native_goal_supported
        if not native:
            return self._goal_runtime_available()
        if known is None:
            try:
                known = self.cli_sessions.supports_goal(session.id)
            except GoalError:
                return False
            with session.condition:
                if session.connected and session.runtime == 'cli':
                    session.native_goal_supported = known
                    session.access = self._access(session.origin, session)
                    session.changed()
        return known is True

    def _refresh_session_goal(self, session):
        if not self._session_goal_available(session):
            return False
        with session.condition:
            native = session.connected and session.runtime == 'cli'
            due = time.monotonic() >= session.native_goal_refresh_at
        if native and due:
            try:
                goal = normalize_goal_result(self.cli_sessions.get_goal(session.id))
            except GoalError:
                return True
            with session.condition:
                if session.connected and session.runtime == 'cli' and session.state is not None:
                    if session.state.get('threadGoal') != goal:
                        session.state = {**session.state, 'threadGoal': goal}
                        session.changed()
                    session.native_goal_refresh_at = time.monotonic() + 2
        return True

    def _save_goal_commands(self):
        target = self.goal_commands_path.with_suffix('.tmp')
        target.write_text(json.dumps(self.goal_commands, ensure_ascii=False), encoding='utf-8')
        target.chmod(0o600)
        target.replace(self.goal_commands_path)

    def _native_goal_state(self, thread_id, *, strict=False):
        session = self.live.get(thread_id)
        if not self.local and not (session and session.origin in ('cli', 'ide') and session.connected and session.runtime == 'cli'):
            raise GoalUnsupported('대상 모드는 아직 지원되지 않습니다. SSH 데스크톱 세션')
        if self.goal or session and session.origin in ('cli', 'ide') and session.runtime == 'cli':
            try:
                native = self._goal_call('get_goal', thread_id)
                # A successful empty answer is authoritative. Do not let a stale
                # desktop snapshot resurrect a goal that native state has cleared.
                return normalize_goal_result(native)
            except GoalUnsupported:
                if session and session.runtime == 'cli':
                    raise
            except GoalError:
                if strict or session and session.runtime == 'cli':
                    raise
        native = normalize_goal(read_native_goal(self.codex_home, thread_id))
        if strict and native is None and not native_goal_absent(self.codex_home, thread_id):
            raise GoalUnavailable('네이티브 타겟 상태를 확인할 수 없습니다. 나중에 새로고침하세요.')
        return native

    def _reconcile_goal_commands(self, thread_id):
        """Promote unknown commands that authoritative native state now proves.

        A goal RPC can succeed while the post-write snapshot read races the
        desktop owner. That outcome is durable and unknown, but it must not be
        replayed. Later reads may safely close the ledger when SQLite or
        GoalRPC proves the requested state.
        """
        with self.submit_lock:
            pending = [(key, copy.deepcopy(value)) for key, value in self.goal_commands.items()
                       if key.startswith(thread_id + ':') and value.get('state') in ('unknown', 'sent', 'pending')]
        if not pending:
            return
        try:
            native = self._native_goal_state(thread_id, strict=True)
        except GoalError:
            return
        confirmed_keys = []
        for key, command in pending:
            objective = (command.get('objective') or '').strip()
            action = command.get('action')
            proved = goal_state_confirms_command(command, native)
            if proved:
                confirmed_keys.append((key, command))
        if not confirmed_keys:
            return
        with self.submit_lock:
            for key, command in confirmed_keys:
                stored = self.goal_commands.get(key)
                if not stored or stored.get('state') not in ('unknown', 'sent', 'pending'):
                    continue
                action = command.get('action')
                status = {'create': 'active', 'pause': 'paused', 'resume': 'active',
                          'cancel': 'cancelled', 'edit': 'paused'}.get(action)
                stored['state'] = 'confirmed'; stored['sent'] = True
                stored['confirmedAt'] = time.time()
                stored['response'] = {'status': status, 'confirmed': True,
                                      'reconciled': True, 'result': native, 'transitionId': key.split(':')[-1],
                                      'uiLocale': stored.get('uiLocale')}
                if action == 'cancel':
                    objective = (command.get('objective') or '').strip()
                    for old_key, old in self.goal_commands.items():
                        if (old_key.startswith(thread_id + ':') and old.get('action') == 'create' and
                                old.get('objective', '').strip() == objective):
                            old['goalCancelled'] = True
                self._save_goal_commands()

    def _goal_command(self, session, thread_id, request_id, action, *, objective=None, status=None, ui_locale=None, expected=None):
        uuid.UUID(request_id)
        if action not in ('create', 'pause', 'resume', 'cancel', 'edit'):
            raise ValueError('잘못된 대상 작업')
        key = thread_id + ':' + request_id
        if expected is not None and not isinstance(expected, dict):
            raise ValueError('대상 상태가 잘못되었습니다.')
        objective = (objective or '').strip()
        if action in ('create', 'pause', 'resume', 'edit') and not objective:
            raise ValueError('현재 채팅에는 대상이 없습니다.')
        if len(objective) > 4000:
            raise ValueError('대상 콘텐츠는 다음을 초과할 수 없습니다. 4000 성격')
        fingerprint = goal_command_fingerprint(action, objective, status)
        expected_status = {'create': 'active', 'resume': 'active', 'pause': 'paused', 'edit': 'paused'}.get(action)
        # Goal commands mutate one native object and are observed asynchronously,
        # so serialize every bridge-side transition before checking the ledger.
        with self.goal_lock:
            self._reconcile_goal_commands(thread_id)
            native = self._native_goal_state(thread_id, strict=True)
            with self.submit_lock:
                command = self.goal_commands.get(key)
                if command:
                    if command.get('fingerprint') != fingerprint:
                        raise ValueError('동일한 타겟 작업 ID를 다른 콘텐츠에 사용할 수 없습니다.')
                    if command.get('state') == 'confirmed':
                        response = copy.deepcopy(command.get('response') or {})
                        response.update({'status': response.get('status') or expected_status or 'cancelled',
                                         'confirmed': True, 'duplicate': True})
                        return response
                    if command.get('state') == 'failed':
                        raise IPCError(command.get('error') or '대상 작업 실패')
                    # A durable sent/pending command has an unknown delivery result
                    # after restart. The caller may inspect state, but replaying it
                    # automatically could create or clear the wrong goal.
                    return {'status': 'unknown', 'confirmed': False, 'duplicate': True,
                            'error': command.get('error') or '아직 목표 작전 결과는 확인되지 않았다'}
                if expected is not None and (goal_identity(expected) != goal_identity(native) or expected.get('status') != (native or {}).get('status')):
                    raise ValueError("목표가 변경되었습니다. 새로고침하고 다시 시도하세요.")
                command = {'before': native, 'action': action, 'workMode': 'goal', 'objective': objective, 'status': status,
                           'uiLocale': normalize_ui_locale(ui_locale), 'state': 'pending', 'sent': False,
                           'at': time.time(), 'fingerprint': fingerprint}
                self.goal_commands[key] = command
                self._save_goal_commands()

            def confirm(response, *, duplicate=False):
                with self.submit_lock:
                    command['state'] = 'confirmed'; command['sent'] = True
                    if not duplicate:
                        response['transitionId'] = request_id
                    command['confirmedAt'] = time.time(); command['response'] = response
                    if duplicate:
                        response['duplicate'] = True
                    self._save_goal_commands()
                with session.condition:
                    session.changed()
                return response

            def fail(message, *, unknown=False):
                with self.submit_lock:
                    command['state'] = 'unknown' if unknown else 'failed'
                    command['error'] = message; command['sent'] = command.get('sent', False)
                    command['response'] = {'status': 'unknown' if unknown else (expected_status or 'cancelled'),
                                           'confirmed': False, 'error': message}
                    self._save_goal_commands()
                with session.condition:
                    session.changed()

            decision, decision_error, _expected = plan_goal_command(action, objective, native, status=status)
            if decision == 'duplicate':
                return confirm({'status': expected_status or 'cancelled', 'confirmed': True,
                                'result': native, 'uiLocale': command['uiLocale']}, duplicate=True)
            if decision == 'invalid':
                fail(decision_error)
                raise ValueError(decision_error)

            rpc_methods = {'create': ('set_goal', objective), 'pause': ('set_goal_status', 'paused'),
                           'resume': ('set_goal_status', 'active'), 'cancel': ('clear_goal', None), 'edit': ('edit_goal', objective)}
            rpc_method, rpc_arg = rpc_methods[action]
            with self.submit_lock:
                command['sent'] = True; command['state'] = 'sent'; command['attemptedAt'] = time.time()
                self._save_goal_commands()
            with session.condition:
                session.changed()
            try:
                if action == 'edit':
                    result = self._goal_call('edit_goal', thread_id, objective, (native or {}).get('tokenBudget'))
                elif rpc_arg is None:
                    result = self._goal_call(rpc_method, thread_id)
                else:
                    result = self._goal_call(rpc_method, thread_id, rpc_arg)
            except GoalUnsupported as exc:
                fail("이 Codex 버전은 네이티브 목표를 지원하지 않습니다.")
                raise IPCError("이 Codex 버전은 네이티브 목표를 지원하지 않습니다.") from exc
            except GoalError as exc:
                # Timeout and disconnect leave delivery unknown; ordinary native
                # errors are deterministic failures. Neither is replayed by id.
                unknown = isinstance(exc, GoalUnavailable) or 'timeout' in str(exc).lower() or '타임아웃' in str(exc)
                fail(str(exc), unknown=unknown)
                raise IPCError(str(exc)) from exc

            try:
                native = self._native_goal_state(thread_id, strict=True)
            except GoalError as exc:
                fail(str(exc), unknown=True)
                raise IPCError('대상 작업이 전송되었지만 아직 상태가 확인되지 않았습니다.') from exc
            if session.runtime == 'cli':
                with session.condition:
                    if session.state is not None:
                        session.state = {**session.state, 'threadGoal': native}
                        session.native_goal_refresh_at = time.monotonic() + 2
                        session.changed()
            confirmed = goal_state_confirms_command(command, native)
            if action == 'cancel':
                if confirmed:
                    with self.submit_lock:
                        for old_key, old in self.goal_commands.items():
                            if old_key.startswith(thread_id + ':') and old.get('action') == 'create' and old.get('objective', '').strip() == objective:
                                old['goalCancelled'] = True
                        self._save_goal_commands()
                    with session.condition:
                        if session.state is not None:
                            session.state = {**session.state, 'threadGoal': None}
                        session.changed()
                    return confirm({'status': 'cancelled', 'confirmed': True, 'result': result})
            elif confirmed:
                return confirm({'status': expected_status, 'confirmed': True, 'result': native,
                                'uiLocale': command['uiLocale']})
            fail('대상 작업이 전송되었지만 아직 상태가 확인되지 않았습니다.', unknown=True)
            raise IPCError('대상 작업이 전송되었지만 아직 상태가 확인되지 않았습니다.')

    def _upload_gc(self):
        while not self.closed.wait(60):
            try:
                with self.submit_lock:
                    protected=set()
                    for value in self.submissions.values():
                        if value.get("status") in ("queued", "unknown", "accepted"):
                            protected.update(value.get("attachments") or [])
                removed=self.uploads.collect(protected=protected)
                if removed:
                    logging.getLogger(__name__).info("Removed %d expired upload(s)", removed)
            except Exception:
                logging.getLogger(__name__).exception("Upload cleanup failed")

    def _save_creations(self):
        target = self.creations_path.with_suffix('.tmp')
        target.write_text(json.dumps(self.creations, ensure_ascii=False), encoding='utf-8')
        target.chmod(0o600)
        target.replace(self.creations_path)

    def _desktop_projects(self, *, include_local=True):
        projects = self.hosts.projects()
        if not include_local or self.host != 'local' or not isinstance(self.store, SessionStore):
            return projects
        try:
            roots = self.store.native_project_roots()
        except StoreUnavailable:
            roots = []
        return desktop_choices(self.codex_home, projects, roots)

    def project_host(self, key):
        if not isinstance(key, str):
            raise ValueError('컴퓨터를 선택해주세요 App 다음에 저장된 프로젝트')
        if key in ('local|independent', self.host+'|independent') and self.local:
            return self.host
        hosts = {self.host} if self.host.startswith('codex:') else {'local', *self.hosts.hosts()}
        project = self.directory_projects.get(key)
        if project is None:
            project = next((row for row in self._desktop_projects(include_local=key.startswith('local|'))
                            if row['key'] == key), None)
        if project and project['host'] in hosts:
            return project['host']
        if key.startswith('cli|'):
            host, _, digest = key[4:].rpartition('|')
            if host in hosts and re.fullmatch('[0-9a-f]{20}', digest):
                return host
        raise ValueError('컴퓨터를 선택해주세요 App 다음에 저장된 프로젝트')

    def projects(self, host=None):
        if host is not None and host not in ({self.host} if self.host.startswith('codex:') else {'local', *self.hosts.hosts()}):
            raise ValueError('项目环境不存在')
        hosts = ({self.host} if self.host.startswith('codex:') else {'local', *self.hosts.hosts()}) if host is None else {host}
        projects = [dict(project, type=project.get('type', 'desktop'))
                    for project in self.directory_projects.list(hosts)]
        def identity(project):
            cwd = project.get('cwd') or ''
            cwd = os.path.normcase(os.path.realpath(cwd)) if project['host'] == 'local' else cwd.rstrip('/')
            return project['host'], cwd, project.get('type', 'desktop')
        known = {identity(project): project for project in projects}
        for project in self._desktop_projects(include_local='local' in hosts):
            if project['host'] not in hosts:
                continue
            key = identity(project)
            if key in known:
                existing = known[key]
                if project.get('directoryIdentity'):
                    # 오래된 폴더 키를 새 대상에 재사용하지 않는다. 활성 앱의 선택 항목을 다시 제시한다.
                    if existing.get('directoryIdentity') and existing['directoryIdentity'] != project['directoryIdentity']:
                        existing.clear()
                    else:
                        project = dict(project, key=existing['key'])
                    existing.update(project, type='desktop')
                existing['nativeProject'] = True
            else:
                row = dict(project, type='desktop', nativeProject=True)
                projects.append(row)
                known[key] = row
        candidates = [(self.host, self)] if self.host in hosts else []
        if self.host == 'local':
            for remote_host in self.hosts.hosts():
                if remote_host in hosts:
                    candidates.append((remote_host, self.for_host(remote_host)))
        def read(candidate):
            try:
                if host is None and isinstance(candidate[1].store, RemoteStore):
                    return candidate[1].store.poll('list', {'limit': 500})
                return candidate[1].store.list(limit=500)
            except (StoreUnavailable, RemoteUnavailable):
                return []
        with ThreadPoolExecutor(max_workers=max(1, min(4, len(candidates)))) as pool:
            groups = list(pool.map(read, candidates))
        seen = {(project['host'], project['cwd']) for project in projects if project.get('type') == 'cli'}
        for (host, bridge), rows in zip(candidates, groups):
            for row in rows:
                cwd = row.get('cwd')
                if row.get('origin') not in ('cli', 'ide') or not isinstance(cwd, str) or not cwd or (host, cwd) in seen:
                    continue
                seen.add((host, cwd))
                label = self.host_label if host == self.host else self.hosts.hosts()[host].get('displayName', host)
                projects.append({'key': 'cli|' + host + '|' + hashlib.sha256(cwd.encode()).hexdigest()[:20],
                                 'type': 'cli', 'host': host, 'hostLabel': label,
                                 'name': project_path_name(cwd) or cwd, 'cwd': cwd})
        for project in projects:
            project['environment'] = project.get('type', 'desktop') + '|' + project['host']
        return projects

    def project_environments(self):
        hosts = {self.host: {'displayName': self.host_label}} if self.host.startswith('codex:') else {'local': {'displayName': '이 컴퓨터'}, **self.hosts.hosts()}
        return [{'key': kind + '|' + host, 'type': kind, 'surface': kind, 'host': host,
                 'hostLabel': info.get('displayName') or info.get('alias') or host,
                 'name': (info.get('displayName') or info.get('alias') or host) +
                         (' · Codex App' if kind == 'desktop' else ' · Codex CLI')}
                for host, info in hosts.items() for kind in (('cli',) if self.host.startswith('codex:') else ('desktop', 'cli'))]

    @operation(host='host')
    def register_project(self, path, create=False, host='local', kind='desktop'):
        if kind not in ('desktop', 'cli'):
            raise ValueError('알 수 없는 채팅 유형')
        if host == self.host and self.local:
            identity = project_directory(path, create)
            label = '이 컴퓨터'
        else:
            info = self.hosts.hosts().get(host)
            if info is None: raise ValueError('등록된 실행 호스트를 선택하세요.')
            source = source_text('features/sessions/create.py')
            source += '\nprint(json.dumps(project_directory(**' + payload({'value': path, 'create': create}) + ')))\n'
            identity = ssh_read(info['alias'], source)
            label = info.get('displayName') or info['alias']
        return self.directory_projects.save(host, label, identity,
            scope='cli' if kind == 'cli' else None, type=kind, environment=kind+'|'+host,
            hostIdentity=None if host == self.host and self.local else info['alias'])

    @operation(host='host')
    def project_directories(self, host, path=None, hidden=False, name=None, identity=None):
        if host == self.host and self.local: return project_directory_listing(path, hidden, name, identity)
        info = self.hosts.hosts().get(host)
        if info is None: raise ValueError('등록된 실행 호스트를 선택하세요.')
        source = source_text('features/sessions/create.py')
        source += '\nprint(json.dumps(project_directory_listing(**' + payload({'value':path,'hidden':hidden,'name':name,'identity':identity}) + ')))\n'
        return ssh_read(info['alias'], source)

    @operation(project='key')
    def project_trust(self, key, confirmed=False, confirmation=None):
        if type(confirmed) is not bool or not isinstance(key, str):
            raise ValueError('디렉터리 신뢰 요청이 잘못되었습니다.')
        project = self.directory_projects.get(key)
        if not project:
            if not confirmed and any(row['key'] == key for row in self._desktop_projects(include_local=key.startswith('local|'))):
                return {'required': False}
            raise ValueError('프로젝트 디렉터리를 다시 선택하세요.')
        if project.get('type') != 'desktop':
            raise ValueError('선택해주세요 Codex App 프로젝트')
        token = hashlib.sha256(json.dumps(project, sort_keys=True).encode()).hexdigest()
        if confirmed and confirmation != token:
            raise ValueError('所选项目已变化，请重新确认')
        if project['host'] == 'local':
            result = project_trust(self.catalog_reader.executable, self.codex_home,
                                   project['directoryIdentity'], confirmed)
        else:
            info = self.hosts.hosts().get(project['host'])
            if not info or info['alias'] != project.get('hostIdentity'):
                raise ValueError('原 SSH 主机配置已变化，请重新选择项目')
            source = source_text('features/sessions/create.py')
            source += '\nimport shutil\nhome=Path(os.environ.get("CODEX_HOME", str(Path.home()/".codex")))\n'
            source += 'runtime=shutil.which("codex") or str(Path.home()/".local/bin/codex")\n'
            source += 'print(json.dumps(project_trust(runtime, home, **' + payload({
                'identity': project['directoryIdentity'], 'confirmed': confirmed}) + ')))\n'
            result = ssh_read(info['alias'], source, timeout=90)
        return dict(result, required=not result['trusted'], confirmation=token,
                    environment=project['hostLabel'] + ' · Codex App')

    def _saved_desktop_project(self, cwd, host='local'):
        if host != 'local':
            return next((row for row in self.hosts.projects() if row['host'] == host and
                         row['cwd'].rstrip('/') == cwd.rstrip('/')), None)
        canonical = os.path.normcase(os.path.realpath(cwd))
        try:
            native = self.store.native_projects_at(cwd)
        except StoreMissing:
            native = []
        except StoreUnavailable as exc:
            raise CreationUnavailable(str(exc)) from exc
        if len(native) > 1:
            raise CreationUnavailable('此目录对应多个原生项目，请在电脑 App 确认项目归属后重试')
        if native:
            return native[0]
        # 앱 사이드바가 세션 DB보다 먼저 갱신될 수 있다.
        for row in self._desktop_projects():
            if row['host'] == 'local' and os.path.normcase(os.path.realpath(row['cwd'])) == canonical:
                return dict(row, id=row.get('nativeProjectId'))
        return None

    def _confirm_desktop_project(self, project, entry):
        host = project['host']
        cwd = project['cwd']
        if host == 'local':
            if project.get('directoryIdentity'):
                cwd = project_directory(cwd, expected=project['directoryIdentity'])['cwd']
        else:
            info = self.hosts.hosts().get(host)
            if not info or info['alias'] != project.get('hostIdentity'):
                raise ValueError('原 SSH 主机配置已变化，请重新选择项目')
            source = source_text('features/sessions/create.py')
            source += '\nprint(json.dumps(project_directory(**' + payload({
                'value': cwd, 'expected': project['directoryIdentity']}) + ')))\n'
            ssh_read(info['alias'], source)
        native = self._saved_desktop_project(cwd, host)
        if native is None:
            if project.get('nativeProject'):
                # 목록에서 선택한 기존 프로젝트가 사라졌으면 새 프로젝트를 등록하지 않는다.
                raise CreationUnavailable('프로젝트 등록이 변경되었습니다. 데스크톱 앱에서 프로젝트를 확인한 뒤 다시 선택하세요.')
            if entry.get('phase') in ('registering-project', 'project-ready'):
                raise CreationError('原生项目登记结果尚未确认，请在电脑 App 完成目录确认后重试同一请求；尚未创建聊天')
            # Validate and prepare only this host's import before recording a launch.
            config = self.hosts.project_import(project) if host != 'local' else None
            entry['phase'] = 'registering-project'
            self._save_creations()
            try:
                if config is None:
                    open_project_in_desktop(cwd)
                else:
                    self.hosts.write_project_import(config, private_json)
                    apply_desktop_config()
            except (OSError, CreationError, subprocess.SubprocessError) as exc:
                raise CreationError('原生项目打开结果尚未确认，请检查电脑 App；尚未创建聊天，不会重复登记') from exc
            deadline = time.monotonic() + 12
            while native is None and time.monotonic() < deadline:
                time.sleep(.25)
                native = self._saved_desktop_project(cwd, host)
            if native is None:
                raise CreationError("데스크톱 앱에서 프로젝트 폴더를 확인한 후 이 요청을 다시 시도하세요. 채팅이 생성되지 않았습니다. 등록은 반복되지 않습니다.")
        native_id = native.get('id')
        if any(expected and expected != native_id for expected in
               (entry.get('nativeProjectId'), project.get('nativeProjectId'))):
            raise CreationUnavailable('프로젝트 등록이 변경되었습니다. 데스크톱 앱에서 프로젝트를 확인한 뒤 다시 선택하세요.')
        if native_id:
            entry['nativeProjectId'] = native_id
        entry['phase'] = 'project-ready'
        self._save_creations()
        return dict(project, nativeProject=True, nativeProjectId=native_id,
                    name=native.get('name') or project.get('name'))

    def creation_models(self, project_key=None, kind='desktop', refresh=False, host=None, path=None):
        if self.host.startswith('codex:'):
            kind = 'cli'
        if kind not in ('desktop', 'cli'):
            raise ValueError('알 수 없는 채팅 유형')
        if project_key in ('local|independent', self.host+'|independent') and self.local:
            root = self.data_dir/'independent-chats'
            project = {'host': self.host, 'cwd': str((root if root.is_dir() else self.data_dir).resolve())}
        elif project_key:
            project = next((row for row in self.projects(host=self.project_host(project_key))
                            if row['key'] == project_key and (row.get('type') or 'desktop') == kind), None)
        elif path and host:
            environment = next((row for row in self.project_environments() if row['host'] == host and
                                (row.get('type') or row.get('kind') or row.get('surface') or 'desktop') == kind), None)
            if environment is None:
                raise ValueError('운영환경이 변경되었습니다. 다시 선택해주세요.')
            if host == self.host and self.local:
                cwd = project_directory(path)['cwd']
            else:
                source = source_text('features/sessions/create.py')+'\nprint(json.dumps(project_directory(**'+payload({'value': path})+')))\n'
                cwd = ssh_read(self.hosts.hosts()[host]['alias'], source)['cwd']
            project = {'host': host, 'cwd': cwd}
        else:
            project = None
        if project is None:
            raise ValueError('컴퓨터를 선택해주세요 App 다음에 저장된 프로젝트')
        target = self.for_host(project['host'])
        if kind == 'cli':
            try:
                config = target.cli_sessions.creation_context(project['cwd'])
                provider = config.get('model_provider') or 'openai'
                value = target._native_models(None, project['cwd'], provider, refresh=refresh)
            except AppServerError as exc:
                raise CreationError(str(exc)) from exc
            value = {**value, 'currentModel': config.get('model'), 'currentEffort': config.get('model_reasoning_effort')}
        else:
            value = target.catalog_reader.get_kind('models', project['cwd'], refresh=refresh)
        return {**value, 'capabilities': {'models': True, 'effort': True, 'manualModels': True,
                                         'manualEffort': True, 'catalogOnlyEfforts': ['persistent']}}

    @operation(project='project_key')
    def create_chat(self, project_key, title, request_id, kind='desktop', model_options=None, project_version=None):
        from bridge.features.sessions.creation_models import intent
        model_options = model_options or {}
        if self.host.startswith('codex:'):
            kind = 'cli'
        if not isinstance(request_id, str):
            raise ValueError('创建请求标识无效')
        uuid.UUID(request_id)
        if not isinstance(title, str) or len(title.strip()) > 120:
            raise ValueError('聊天名称不能超过 120 字')
        if kind not in ('desktop', 'cli'):
            raise ValueError('未知聊天类型')
        available = [project for project in self.projects(host=self.project_host(project_key))
                     if (project.get('type') or 'desktop') == kind]
        project = next((p for p in available if p['key'] == project_key), None)
        if self.local and project_key in ('local|independent', self.host+'|independent'):
            project = {'host': self.host, 'cwd': None}
        if project is None:
            if project_version is not None or self.directory_projects.get(project_key):
                raise ValueError('项目目录已变化，请重新选择目录')
            raise ValueError('请选择电脑 App 中已保存的项目')
        if project_version is not None and project_version != project.get('projectVersion'):
            raise ValueError('项目目录已变化，请重新选择目录')
        title = title.strip()
        with self.create_lock:
            entry = self.creations.get(request_id)
            if entry:
                if (entry['project'] != project_key or entry['title'] != title or
                        entry.get('kind', 'desktop') != kind or
                        intent(entry.get('modelOptions', {})) != intent(model_options) or
                        entry.get('cwd', project['cwd']) != project['cwd']):
                    raise ValueError('同一创建请求不能用于不同内容')
                if not entry.get('id') and entry.get('phase') not in ('registering-project', 'project-ready'):
                    raise CreationError('上次创建结果尚不确定，请先刷新聊天列表并检查电脑 App，避免重复创建')
                if (not entry.get('id') and kind == 'desktop' and entry.get('directoryIdentity') is not None and
                        entry['directoryIdentity'] != project.get('directoryIdentity')):
                    raise CreationUnavailable('선택한 프로젝트 폴더가 바뀌었습니다. 폴더를 다시 선택해 새 채팅을 만들어 주세요.')
            # 프로젝트 등록을 기다리는 동안 모델 지원이 바뀔 수 있다. 이미 만든 채팅은 그대로 복구한다.
            if model_options and not (entry and entry.get('id')):
                from bridge.features.sessions.creation_models import validate
                validate(model_options, self.creation_models(project_key, kind, refresh=bool(entry)))
            if not entry:
                if project.get('hostIdentity') and self.hosts.hosts().get(project['host'], {}).get('alias') != project['hostIdentity']:
                    raise ValueError('原 SSH 主机配置已变化，请重新选择项目')
                if kind == 'cli':
                    cli_bridge = self.for_host(project['host'])
                    if (not cli_bridge.local and
                            cli_bridge.cli_sessions.alias != self.hosts.hosts()[project['host']]['alias']):
                        raise ValueError('原 SSH 主机配置已变化，请重启网关后重新选择项目')
                if kind == 'desktop':
                    self.ipc.connect()
                entry = {'project': project_key, 'title': title, 'kind': kind,
                         'cwd': project['cwd'], 'host': project['host'],
                         'directoryIdentity': project.get('directoryIdentity'), 'at': time.time()}
                if model_options:
                    entry['modelOptions'] = model_options
                self.creations[request_id] = entry
                self._save_creations()
            if not entry.get('id'):
                if kind == 'desktop' and (
                        project['host'] == 'local' and project.get('nativeProject') or
                        project.get('directoryIdentity') and (not project.get('nativeProject') or
                            entry.get('phase') in ('registering-project', 'project-ready'))):
                    try:
                        project = self._confirm_desktop_project(project, entry)
                    except CreationUnavailable:
                        # 최초 등록을 시도하기 전에 거절된 요청은 같은 ID로 다시 시도할 수 있다.
                        if not entry.get('phase'):
                            del self.creations[request_id]
                            self._save_creations()
                        raise
                if kind == 'cli':
                    def mark_started():
                        entry['started'] = True
                        self._save_creations()

                    def mark_created(created_id):
                        entry['id'] = created_id
                        self._save_creations()

                    try:
                        if project.get('directoryIdentity'):
                            if cli_bridge.local:
                                project_directory(project['cwd'], expected=project['directoryIdentity'])
                            else:
                                source = source_text('features/sessions/create.py')
                                source += '\nprint(json.dumps(project_directory(**' + payload({
                                    'value': project['cwd'], 'expected': project['directoryIdentity']}) + ')))\n'
                                ssh_read(cli_bridge.cli_sessions.alias, source)
                        if (not cli_bridge.local and
                                cli_bridge.cli_sessions.alias != self.hosts.hosts().get(project['host'], {}).get('alias')):
                            raise ValueError('原 SSH 主机配置已变化，请重启网关后重新选择项目')
                        runtime_cwd = project['cwd'] or independent_directory(self.data_dir, request_id)
                        state = cli_bridge.cli_sessions.create(
                            runtime_cwd, title, on_start=mark_started, on_created=mark_created,
                            **{key: model_options[key] for key in ('model', 'effort') if key in model_options})
                        thread_id = state['id']
                    except AppServerUnavailable:
                        if not entry.get('started'):
                            del self.creations[request_id]
                            self._save_creations()
                        raise
                elif project['host'] == 'local':
                    try:
                        cwd = (project_directory(project['cwd'], expected=project['directoryIdentity'])['cwd']
                               if project.get('directoryIdentity') else project['cwd']) or independent_directory(self.data_dir, request_id)
                        native_project = ({'name': project.get('name'),
                            'required': bool(project.get('projectVersion') and not project.get('legacyProject') or
                                             project.get('directoryIdentity') and not project.get('nativeProject'))} if project['cwd'] else None)
                        if project.get('nativeProjectId'):
                            native_project.update(id=project['nativeProjectId'], required=True)
                        if entry.get('phase') == 'project-ready':
                            entry['phase'] = 'creating-thread'
                            self._save_creations()
                        thread_id = create_empty(self.catalog_reader.executable, self.codex_home, cwd, title,
                                                 directory_identity=project.get('directoryIdentity'),
                                                 project=native_project, **{key: model_options[key] for key in ('model', 'effort') if key in model_options})
                        entry['runtimeCwd'] = cwd
                    except CreationUnavailable:
                        # No thread was started. Keep an actual registration or
                        # directory identity pinned across retries, not a bare path.
                        if (entry.get('phase') == 'creating-thread' and
                                (entry.get('nativeProjectId') or entry.get('directoryIdentity') is not None)):
                            entry['phase'] = 'project-ready'
                        else:
                            del self.creations[request_id]
                        self._save_creations()
                        raise
                else:
                    host = self.hosts.hosts()[project['host']]
                    source = source_text('features/sessions/create.py')
                    source += '\nimport shutil\nhome=Path(os.environ.get("CODEX_HOME", str(Path.home()/".codex")))\n'
                    source += 'runtime=shutil.which("codex") or str(Path.home()/".local/bin/codex")\n'
                    if project.get('directoryIdentity'):
                        source += 'project_directory(**' + payload({'value': project['cwd'], 'expected': project['directoryIdentity']}) + ')\n'
                    source += 'print(json.dumps({"id":create_empty(runtime, home, **' + payload({'cwd': project['cwd'], 'title': title,
                        **{key: model_options[key] for key in ('model', 'effort') if key in model_options}}) + ')}))\n'
                    if entry.get('phase') == 'project-ready':
                        entry['phase'] = 'creating-thread'
                        self._save_creations()
                    thread_id = ssh_read(host['alias'], source, timeout=90)['id']
                uuid.UUID(thread_id)
                entry['id'] = thread_id
                if kind == 'desktop' and model_options:
                    entry['modelSettingsPhase'] = 'pending'
                self._save_creations()
                if kind == 'cli':
                    bridge = cli_bridge
                    with bridge.lock:
                        session = bridge.live.setdefault(thread_id, LiveSession(thread_id, question_skips=bridge.question_skips))
                    with session.condition:
                        session.origin = 'cli'
                        session.origin_verified = True
                        session.saved_cwd = runtime_cwd
                        session.saved_provider = state['modelProvider']
                        session.runtime = 'cli'
                        session.owner = 'cli:' + thread_id
                        session.connected = True
                        session.state = state
                        session.access = bridge._access('cli', session)
                        session.changed()
            bridge = self.for_host(entry['host'])
            if isinstance(bridge.store, RemoteStore):
                with bridge.store.lock:
                    bridge.store.cache.clear()
            if kind == 'cli':
                return {'id': entry['id'], 'host': entry['host'], 'opened': False,
                        'message': 'CLI 聊天已创建，可在此继续'}
            try:
                open_in_desktop(entry['id'], entry['host'])
                opened = True
            except (OSError, CreationError, subprocess.SubprocessError):
                opened = False
            self._complete_creation_settings(entry, bridge)
            return {'id': entry['id'], 'host': entry['host'], 'opened': opened,
                    'message': '已创建，正在连接桌面 App' if opened else '聊天已创建，请在电脑 App 打开后重新连接'}

    def _complete_creation_settings(self, entry, bridge):
        # An empty thread's temporary creator does not own Desktop's composer.
        # Complete the explicit creation through that original owner, never from
        # passive history/attachment or by overriding the account's defaults.
        phase = entry.get('modelSettingsPhase')
        if phase not in ('pending', 'unknown'):
            return
        try:
            session = bridge._target(entry['id'])
        except (IPCError, StoreUnavailable) as exc:
            raise CreationError('聊天已创建，所选模型尚未应用；请重试本次创建以继续连接同一聊天，不会重复创建') from exc
        choice = entry['modelOptions']
        effort = choice.get('effort')
        with session.action_lock:
            with session.condition:
                state = session.state or {}
                expected_cwd = entry.get('runtimeCwd') or entry.get('cwd')
                if (session.runtime != 'desktop' or state.get('id') != entry['id'] or
                        not same_cwd(expected_cwd, state.get('cwd'), bridge.local and os.name == 'nt') or
                        not state.get('modelProvider') or
                        session.saved_provider and session.saved_provider != state['modelProvider']):
                    raise CreationError('聊天已创建，但原桌面会话身份尚未确认；请重新连接同一聊天，不要重复创建')
                confirmed = state.get('latestModel') == choice['model'] and (effort is None or session.view().get('effort') == effort)
                inherits_persistent = effort is None and _inherits_persistent(state)
                if not confirmed and phase == 'unknown':
                    raise CreationError('聊天已创建，但此前模型设置结果仍待核对；请在该聊天确认模型，不会重复提交')
                if not confirmed and (ordered_turns(state) or
                        state.get('threadRuntimeStatus', {}).get('type') != 'idle'):
                    raise CreationError('聊天已有内容或正在运行，未覆盖原生模型设置；请在该聊天确认模型')
            # A matching owner model alone does not validate its inherited effort.
            # Reading the catalog must not replay an uncertain settings write.
            if confirmed and inherits_persistent:
                try:
                    catalog = bridge.catalog(session.id, refresh=True, kind='models')
                except (IPCError, ValueError) as exc:
                    raise CreationError('聊天已创建，但模型设置尚未确认；请在该聊天确认模型，不会重复提交') from exc
                known = next((row for row in catalog['models'] if row['id'] == choice['model']), None)
                if not supports_codex_effort(known, 'persistent'):
                    raise CreationError('聊天已创建，所选模型尚未应用：请先选择思考强度')
            if not confirmed:
                entry['modelSettingsPhase'] = 'unknown'
                self._save_creations()
                try:
                    if effort is not None or inherits_persistent:
                        result = bridge._apply_settings(session, choice['model'], effort)
                    else:
                        # API catalogs can explicitly omit reasoning controls.
                        # Preserve native effort rather than inventing a default.
                        result = bridge._call(session, 'thread-follower-update-thread-settings',
                                              {'threadSettings': {'model': choice['model']}})
                        with session.condition:
                            result['confirmed'] = bool(result.get('applied')) and session.condition.wait_for(
                                lambda: session.state.get('latestModel') == choice['model'], timeout=5)
                except ValueError as exc:
                    # Model/catalog validation rejects before dispatching a write.
                    entry['modelSettingsPhase'] = 'pending'
                    self._save_creations()
                    raise CreationError('聊天已创建，所选模型尚未应用：' + str(exc)) from exc
                except IPCError as exc:
                    raise CreationError('聊天已创建，但模型设置结果仍待核对；请在该聊天确认模型，不会重复提交') from exc
                if not result.get('confirmed'):
                    raise CreationError('聊天已创建，但模型设置尚未确认；请在该聊天确认模型，不会重复提交')
            entry['modelSettingsPhase'] = 'applied'
            self._save_creations()

    def _save_actions(self):
        target = self.actions_path.with_suffix('.tmp')
        target.write_text(json.dumps(self.message_actions, ensure_ascii=False), encoding='utf-8')
        target.chmod(0o600)
        target.replace(self.actions_path)

    def _fork_origin(self, thread_id):
        with self.message_lock:
            entry = next((v for v in self.message_actions.values() if v.get('id') == thread_id and v['action'] in ('fork', 'edit-fork')), None)
            return {'id': entry['source'], 'title': entry['sourceTitle'], 'turnId': entry['turnId'], 'host': self.host} if entry else None

    @staticmethod
    def _fork_settings(state):
        result = {'modelProvider': state.get('modelProvider'), 'model': state.get('latestModel')}
        if not all(result.values()):
            raise ValueError("원래 모델 설정을 사용할 수 없습니다. 먼저 다시 연결하세요.")
        effort = _turn_effort(state)
        if effort:
            result['config'] = {'model_reasoning_effort': effort}
        latest = state.get('latestThreadSettings') or {}
        if 'serviceTier' in latest:
            result['serviceTier'] = latest['serviceTier']
        permissions = state.get('currentPermissions') or {}
        profile = latest.get('activePermissionProfile', permissions.get('activePermissionProfile'))
        if profile and profile.get('id'):
            result['permissions'] = profile['id']
        for key in ('approvalPolicy', 'approvalsReviewer', 'runtimeWorkspaceRoots'):
            if key in latest or key in permissions:
                result[key] = latest[key] if key in latest else permissions[key]
        return result

    @contextmanager
    def _resolve_message_action(self, session, body, sync_cursor):
        cursor = body['key']
        with session.condition:
            if not sync_cursor:
                timeline = session.timeline
                timeline.update(session.view(), limit=session.timeline_limit)
                position = timeline.position(cursor)
                if position is None:
                    raise ValueError(fork_source.CHANGED)
                yield timeline, timeline.rows[position]
                return

            key = cursor.partition('.')[2]
            state = session.state or {}
            owner_turns = {turn.get('turnId'): turn for turn in ordered_turns(state)}
            view = session.view(process_bodies=False)
            editing = body['action'] == 'edit-fork'
            paged_fork = (body['action'] in ('fork', 'edit-fork') and self.local and session.runtime == 'desktop' and
                          not self._native_history_complete(state))
            if not paged_fork:
                view['turns'] = [turn for turn in view['turns'] if turn['id'] in owner_turns]
            timeline = Timeline()
            timeline.update(view, conversation=True)
            position = timeline.positions.get(key)
            row = timeline.rows[position] if position is not None else None
            if row and row['turnId'] in owner_turns and (
                    not paged_fork or self._native_turn_items_complete(owner_turns[row['turnId']])):
                yield timeline, row
                return
            # 이전 페이지가 이미 화면에만 남았을 때도 클라이언트의 ID는 조회 위치로만 사용한다.
            turn_id = row['turnId'] if row else body.get('turnId')
            if (not paged_fork or not isinstance(turn_id, str) or not turn_id or len(turn_id) > 256 or
                    not re.fullmatch(r'[0-9a-f]{24}-0', key) or
                    (row and (not row['editable' if editing else 'forkable'] or row['version'] != body.get('version'))) or
                    (turn_id in owner_turns and self._native_turn_items_complete(owner_turns[turn_id]))):
                raise ValueError(fork_source.CHANGED)
            label = next(({'model': t.get('model'), 'effort': t.get('effort')}
                          for t in view['turns'] if t['id'] == turn_id), None)
            owner, epoch = session.owner, session.connection_epoch
            cwd, provider = state.get('cwd'), state.get('modelProvider')
        # IPC 조회 동안 상태 갱신을 막지 않는다. 재연결로 소유자가 바뀌면 쓰기 전에 중단한다.
        try:
            with self._thread_source(session) as (request, generation):
                if owner and owner.startswith('desktop-runtime:') and owner != 'desktop-runtime:' + generation:
                    raise ValueError(fork_source.CHANGED)
                row = fork_source.verified_message(request, session.id, cwd, provider, turn_id, key,
                                                   body.get('version'), label, editing=editing)
        except (AppServerError, IPCError, OSError, KeyError, TypeError, AttributeError) as exc:
            raise ValueError('원본 메시지를 확인할 수 없어 분기를 만들지 않았습니다. 다시 연결한 후 시도해 주세요.') from exc
        with session.condition:
            current = session.state or {}
            if (not session.connected or session.owner != owner or session.connection_epoch != epoch or
                    current.get('cwd') != cwd or current.get('modelProvider') != provider or
                    session.runtime != 'desktop' or current.get('id', current.get('sessionId')) != session.id):
                raise ValueError(fork_source.CHANGED)
            # 제목 변경이나 다른 턴의 갱신은 허용하되, 조회한 턴 자체가 바뀐 경우에는 중단한다.
            live = next((t for t in ordered_turns(current) if t.get('turnId') == turn_id), None)
            if live != owner_turns.get(turn_id) or (live is None and self._native_history_complete(current)):
                raise ValueError(fork_source.CHANGED)
            yield timeline, row

    @operation
    def message_action(self, thread_id, body):
        self._require_desktop_feature(thread_id)
        action, identifier = body.get('action'), body.get('id')
        if action not in ('edit', 'fork', 'edit-fork') or not isinstance(identifier, str):
            raise ValueError("잘못된 메시지 작업")
        uuid.UUID(identifier)
        text = body.get('text') if action != 'fork' else None
        if action != 'fork' and (not isinstance(text, str) or not text.strip() or len(text) > 100000):
            raise ValueError("1~100000자의 메시지를 입력하세요.")
        identity = {k: body.get(k) for k in ('action', 'key', 'version')}
        identity.update(source=thread_id, text=text)
        # Durable intent precedes every mutation. An uncertain native edit has no
        # idempotency key, so neither refresh nor a repeated POST may replay it.
        with self.message_lock:
            entry = self.message_actions.get(identifier)
            if entry:
                if any(entry.get(k) != v for k, v in identity.items()):
                    raise ValueError("ID 작업은 다른 콘텐츠에 재사용할 수 없습니다.")
                return self._action_result(entry)
            session = self._target(thread_id)
            cursor = body.get('key', '')
            if not isinstance(cursor, str) or not cursor:
                raise ValueError(fork_source.CHANGED)
            sync_cursor = cursor.startswith('sync.')
            with session.action_lock, (nullcontext() if sync_cursor else session.timeline_lock):
                with self._resolve_message_action(session, body, sync_cursor) as (timeline, row):
                    if row['version'] != body.get('version'):
                        raise ValueError("메시지가 변경되었습니다. 다시 열어보세요.")
                    if action == 'fork' and not row['forkable'] or action != 'fork' and not row['editable']:
                        raise ValueError("이 메시지에는 이 작업을 수행할 수 없습니다.")
                    if row.get('turnStatus') == 'inProgress':
                        raise ValueError("편집하거나 분기하기 전에 현재 회전을 중지하세요.")
                    if action == 'edit':
                        if timeline.meta['latestUserTurnId'] != row['turnId']:
                            raise ValueError('只有最近一条消息可原地编辑，请使用编辑并新建分支')
                        if not session.queue_idle():
                            raise ValueError("현재 작업이 끝나면 메시지를 편집할 수 있습니다.")
                    snapshot = copy.deepcopy(session.state)
                    entry = {**identity, 'turnId': row['turnId'], 'sourceTitle': snapshot.get('title') or '이름없는 채팅',
                             'status': 'unknown', 'at': time.time()}
                    settings = self._fork_settings(snapshot) if action != 'edit' else None
                self.message_actions[identifier] = entry
                self._save_actions()
                if action != 'edit':
                    title = (entry['sourceTitle'][:90] + ' · 나뭇가지')
                    args = dict(cwd=snapshot['cwd'], source_id=thread_id, turn_id=entry['turnId'], title=title, settings=settings)
                    try:
                        if self.local:
                            if self.host.startswith('codex:'):
                                args.update(thread_source='cli', isolated_home=True)
                            child = fork_copy(self.catalog_reader.executable, self.codex_home, **args)
                        else:
                            host = self.hosts.hosts()[self.host]
                            source = source_text('features/sessions/create.py')
                            source += '\nimport shutil\nhome=Path(os.environ.get("CODEX_HOME", str(Path.home()/".codex")))\n'
                            source += 'runtime=shutil.which("codex") or str(Path.home()/".local/bin/codex")\n'
                            source += 'try:\n print(json.dumps({"id":fork_copy(runtime, home, **' + payload(args) + ')}))\n'
                            source += 'except CreationUnavailable as exc:\n print(json.dumps({"unavailable":str(exc)}))\n'
                            result = ssh_read(host['alias'], source, timeout=120)
                            if 'unavailable' in result:
                                raise ForkUnavailable(result['unavailable'])
                            child = result['id']
                    except CreationUnavailable:
                        del self.message_actions[identifier]
                        self._save_actions()
                        raise
                    uuid.UUID(child)
                    if child == thread_id:
                        raise CreationError('잘못된 분기 결과입니다. 데스크톱 채팅 목록을 확인하세요.')
                    entry.update(id=child, status='created')
                    self._save_actions()
                    if isinstance(self.store, RemoteStore):
                        with self.store.lock:
                            self.store.cache.clear()
                    if action == 'fork':
                        return self._action_result(entry)
                    try:
                        target = self._target(child)
                    except (IPCError, OSError, CreationError, RemoteUnavailable):
                        # Creation succeeded; return the child and the unsent draft.
                        # A new edit operation on that child is safe after activation.
                        return self._action_result(entry)
                else:
                    target = session
                entry['status'] = 'unknown'
                self._save_actions()
                params = {'turnId': entry['turnId'], 'message': text, 'shouldSendPermissionOverrides': False}
                tier = (snapshot.get('latestThreadSettings') or {})
                if 'serviceTier' in tier:
                    params['serviceTier'] = tier['serviceTier']
                receipt = self._call(target, 'thread-follower-edit-last-user-turn', params, timeout=90)
                replacement = _remember_started_turn(target, receipt)
                if action == 'edit' and replacement:
                    entry['replacementTurnId'] = replacement
                entry['status'] = 'accepted'
                self._save_actions()
                return self._action_result(entry)

    def _action_result(self, entry):
        return {'status': entry['status'], 'id': entry.get('id', entry['source']), 'host': self.host,
                'action': entry['action'], 'draft': entry['text'] if entry['status'] == 'created' and entry['action'] == 'edit-fork' else None,
                **({'replacementTurnId': entry['replacementTurnId']} if entry.get('replacementTurnId') else {}),
                'source': {'id': entry['source'], 'title': entry['sourceTitle'], 'turnId': entry['turnId']}}

    def for_host(self, host, *, cached=False):
        if host == self.host:
            return self
        if isinstance(host, str) and host.startswith(('wsl:', 'codex:')) and self.entries is not None:
            return self.entries.get(host)
        available = self.hosts.hosts(cached=True) if cached else self.hosts.hosts()
        if self.host != "local" or host not in available:
            raise KeyError("알려지지 않은 SSH 주인")
        with self.lock:
            if host not in self.remote_bridges:
                folder = self.data_dir / 'hosts' / hashlib.sha256(host.encode()).hexdigest()[:16]
                self.remote_bridges[host] = Bridge(self.codex_home, folder, host, available[host]['alias'], ipc_path=self.ipc.path,
                                                  observation_enabled=lambda: self.observation_enabled())
                self.remote_bridges[host].accounts = self.accounts
            return self.remote_bridges[host]

    def ssh_status(self):
        return [{'host': host, 'label': info.get('displayName') or info['alias'],
                 **ssh_connection(info['alias']).status()}
                for host, info in self.hosts.hosts().items()]

    def retry_ssh(self, host):
        info = self.hosts.hosts().get(host) if isinstance(host, str) else None
        if not info:
            raise ValueError('등록된 항목을 선택하세요. SSH 주인')
        target = self.for_host(host)
        if target.store.alias != info['alias']:
            raise ValueError('SSH 호스트 구성이 변경되었습니다. 게이트웨이를 다시 시작한 후 다시 시도해 주세요.')
        retry_ssh(info['alias'])
        with target.store.poll_lock:
            target.store.poll_results.clear()

    def assert_desktop_idle(self, timeout=20, identifiers=None, allow_missing_ipc=False, allow_stopped_app=False,
                            *, desktop_only=False, desktop_executable=None, validate_state=None, allow_quota_error=False):
        """Passively check every desktop owner before an application shutdown.

        The caller holds the account operation gate until shutdown completes.
        Saved rollouts and the gateway's existing follow cache are not evidence
        that a desktop-only or remote task is idle.
        """
        deadline = time.monotonic() + timeout
        unknown = '无法确认 Codex 桌面任务状态，请检查桌面后重试'
        busy = 'Codex 有任务运行或等待确认，请先结束任务再关闭'
        desktop_absent = {}

        def native_connection(host, identifier):
            source = self if host == self.host else self.remote_bridges.get(host)
            if source is None:
                return None
            with source.lock:
                session = source.live.get(identifier)
            return Accounts._native_cli_connection(source, identifier, session)

        def remaining():
            value = deadline - time.monotonic()
            if value <= 0:
                # Strict lifecycle callers still reject an incomplete audit.
                raise TaskAuditIncomplete('Codex 任务核验超时，仍有会话未检查，请稍后重试')
            return value

        def check_submissions(*, final=False):
            blockers = self.accounts.blockers()
            if desktop_only:
                affected = []
                for row in blockers:
                    key = (row.get('host'), row.get('id'))
                    connection = native_connection(*key) if row['reason'] in ('running', 'approval') else None
                    # Defer native routes to this operation's owner audit. Only
                    # its exact no-client-found response can exempt the task.
                    if connection is not None:
                        if not final or desktop_absent.get(key) == connection:
                            continue
                        raise TaskStateUnavailable(unknown)
                    affected.append(row)
                blockers = affected
            if identifiers is not None:
                blocked = [row for row in blockers if row['host'] == self.host and row['id'] in identifiers]
            else:
                blocked = blockers
            if blocked:
                raise DesktopTaskBusy('Codex 有任务或待确认操作，请先处理后再关闭', blocked[0]['reason'])

        check_submissions()
        try:
            # AppHosts normally tolerates damaged metadata for list rendering.
            # A lifecycle decision must not silently lose its remote coverage.
            metadata = self.codex_home / '.codex-global-state.json'
            if metadata.exists() and not isinstance(json.loads(metadata.read_text(encoding='utf-8')), dict):
                raise ValueError('Invalid desktop metadata')
            hosts = self.hosts.lifecycle_hosts() if identifiers is None else {}
            sources = {self.host: self, **{key: value for key, value in self.remote_bridges.items() if key in hosts}}
            if desktop_only:
                for host, source in self.remote_bridges.items():
                    with source.lock:
                        if any(getattr(live, 'runtime', None) == 'cli' and getattr(live, 'connected', False)
                               for live in source.live.values()):
                            sources[host] = source
            for host in hosts:
                remaining()
                if host not in sources:
                    sources[host] = self.for_host(host)
        except TaskAuditIncomplete:
            raise
        except Exception as exc:
            raise ValueError('无法读取 Codex 桌面和 SSH 会话，请检查连接后重试') from exc
        check_submissions()
        # SSH metadata already has its own finite transport timeout. Waiting on
        # these read-only jobs is also bounded by this operation's deadline.
        executor = ThreadPoolExecutor(max_workers=min(4, len(sources)))
        reads = {host: executor.submit(source.store.lifecycle_threads) for host, source in sources.items()} if identifiers is None else {}
        threads = []
        metadata_error = None
        metadata_deadline = time.monotonic() + remaining() / 2
        try:
            for host, source in sources.items():
                source_identifiers = set()
                try:
                    rows = reads[host].result(timeout=max(0, metadata_deadline - time.monotonic())) if identifiers is None else [{'id': sid} for sid in identifiers]
                    source_identifiers = {row['id'] for row in rows}
                    if any(not isinstance(sid, str) or not sid for sid in source_identifiers):
                        source_identifiers = set()
                        raise ValueError('Invalid desktop session metadata')
                except Exception as exc:
                    # Unavailable SSH metadata must not hide a busy local owner.
                    # Retain the gap and inspect every available source first.
                    metadata_error = exc
                if identifiers is None and getattr(source, 'live', None):
                    with source.lock:
                        source_identifiers.update(sid for sid, live in source.live.items() if (
                                           getattr(live, "origin", "desktop") == "desktop" or
                                           (getattr(live, "runtime", "desktop") == "desktop" and getattr(live, "connected", False)) or
                                           (desktop_only and getattr(live, 'runtime', None) == 'cli' and getattr(live, 'connected', False))))
                threads.extend((host, sid) for sid in sorted(source_identifiers))
        finally:
            for read in reads.values():
                read.cancel()
            executor.shutdown(wait=False)
        if metadata_error and not threads:
            raise TaskStateUnavailable('无法读取 Codex 桌面和 SSH 会话，请检查连接后重试') from metadata_error

        condition = threading.Condition()
        followed = {}
        disconnected = False

        def disconnect():
            nonlocal disconnected
            with condition:
                disconnected = True
                condition.notify_all()

        def event(message):
            params = message.get('params', {})
            if not isinstance(params, dict):
                return
            with condition:
                if message.get('method') == 'client-status-changed':
                    if params.get('status') == 'disconnected':
                        for key, record in followed.items():
                            if (record['owner'] == params.get('clientId') and
                                    (not params.get('conversationId') or key == (params.get('hostId'), params['conversationId']))):
                                record['invalid'] = True
                        condition.notify_all()
                    return
                if message.get('method') != 'thread-stream-state-changed':
                    return
                key = (params.get('hostId'), params.get('conversationId'))
                record = followed.get(key)
                if record is None:
                    return
                try:
                    validate_stream_version(message.get('version'))
                    if message.get('sourceClientId') != record['owner']:
                        raise ValueError('Desktop owner changed')
                    change = params['change']
                    if type(change.get('revision')) is not int:
                        raise ValueError('Missing revision')
                    if record['revision'] is not None and change['revision'] < record['revision']:
                        raise ValueError('Stale revision')
                    if change.get('type') == 'snapshot':
                        state = change['conversationState']
                    elif change.get('type') == 'patches' and record['revision'] is not None:
                        if change.get('baseRevision') != record['revision']:
                            raise ValueError('Revision mismatch')
                        state = apply_patches(record['state'], change['patches'])
                    else:
                        raise ValueError('Missing snapshot')
                    if not isinstance(state, dict) or state.get('id') != key[1]:
                        raise ValueError('Session mismatch')
                    validate_stream_state(message.get('version'), state)
                    record.update(state=state, revision=change['revision'])
                except (ValueError, KeyError, IndexError, TypeError, AttributeError):
                    record['invalid'] = True
                condition.notify_all()

        def check_state(record):
            if disconnected or record['invalid'] or record['state'] is None:
                raise TaskStateUnavailable(unknown)
            state = record['state']
            try:
                runtime = state.get('threadRuntimeStatus', {}).get('type')
                # 완료된 응답의 비동기 질문은 채팅에 남지만 네이티브 요청이 아니다.
                requests = state.get('requests', [])
                if not isinstance(requests, list) or not all(isinstance(request, dict) for request in requests):
                    raise TaskStateUnavailable(unknown)
                if requests:
                    raise DesktopTaskBusy(busy, 'approval')
                if (runtime in ('active', 'running', 'waiting', 'busy')
                        or any(turn.get('status') == 'inProgress' for turn in ordered_turns(state))):
                    raise DesktopTaskBusy(busy, 'running')
                if runtime != 'idle':
                    # Quota failures are native systemError states, not idle.
                    # Only the quota continuation preflight may admit this exact
                    # terminal state, and it must still prove the quota failure.
                    eligible_error = (runtime == 'systemError' and allow_quota_error and validate_state is not None
                                      and quota_candidate(SimpleNamespace(connected=True, runtime='desktop', origin='desktop',
                                          owner=record['owner'], state=state)) is not None)
                    if not eligible_error:
                        raise TaskStateUnavailable(unknown)
                if validate_state is not None:
                    validate_state(state, record['owner'])
            except (TypeError, AttributeError, KeyError) as exc:
                raise TaskStateUnavailable(unknown) from exc

        options = {'codex_home': self.ipc.codex_home} if getattr(self.ipc, 'codex_home', None) is not None else {}
        ipc = DesktopIPC(self.ipc.original_path, on_event=event, on_disconnect=disconnect, **options)
        audits = ThreadPoolExecutor(max_workers=min(8, max(1, len(threads))))
        try:
            remaining()
            try:
                handshake = audits.submit(ipc.connect, deadline=deadline)
                try:
                    handshake.result(timeout=remaining())
                except FutureTimeoutError as exc:
                    raise TaskStateUnavailable(unknown) from exc
            except IPCError as exc:
                if isinstance(exc.__cause__, FileNotFoundError):
                    if allow_missing_ipc:
                        return
                    if allow_stopped_app and self.host == 'local':
                        try:
                            executable = (desktop_executable or self.accounts.index.get('desktopExecutable')
                                          or DesktopApp.discover(self.catalog_reader.executable))
                            if not executable:
                                raise TaskStateUnavailable(unknown)
                            app = DesktopApp(executable, self.codex_home)
                            app.validate(self.catalog_reader.executable)
                            if app.processes():
                                raise TaskStateUnavailable(unknown)
                        except (OSError, ValueError, subprocess.SubprocessError) as error:
                            raise TaskStateUnavailable(unknown) from error
                        return
                raise
            def inspect_thread(host, sid, budget, require_absent):
                if time.monotonic() >= deadline or disconnected:
                    return True
                native = native_connection(host, sid) if desktop_only else None
                # The local shared adapter serializes discovery with follows.
                # A follow reads native history before its first snapshot, so
                # both that snapshot and later discoveries can take the time
                # of a native read regardless of how many saved chats exist.
                if not require_absent and host == 'local' and getattr(ipc, 'hosted', False):
                    budget = discovery_timeout = snapshot_timeout = min(30, timeout * 2 / 3)
                else:
                    discovery_timeout, snapshot_timeout = min(11, budget), min(4, budget)
                try:
                    response = ipc.request('thread-owner-discovery', {'hostId': host, 'conversationId': sid},
                                           host=host, timeout=discovery_timeout,
                                           deadline=min(deadline, time.monotonic() + budget))
                except IPCError as exc:
                    if str(exc) == 'no-client-found':
                        if native is not None and native_connection(host, sid) == native:
                            with condition:
                                if disconnected or time.monotonic() >= deadline:
                                    return True
                                desktop_absent[(host, sid)] = native
                            return False
                        live = sources[host].live.get(sid)
                        return bool(live and (getattr(live, 'owner', None) or
                                              getattr(live, 'desktop_restart_recommended', False)))
                    return True
                if require_absent:
                    # A newly loaded owner needs a new full audit. Following
                    # it here would open another long unobserved interval.
                    return True
                owner = response.get('handledByClientId')
                if not isinstance(owner, str) or not owner:
                    return True
                record = {'owner': owner, 'state': None, 'revision': None, 'invalid': False}
                with condition:
                    if disconnected or time.monotonic() >= deadline:
                        return True
                    followed[(host, sid)] = record
                try:
                    ipc.follow(sid, owner, host=host)
                    with condition:
                        condition.wait_for(lambda: record['state'] is not None or record['invalid'] or disconnected,
                                           timeout=min(snapshot_timeout, max(0, deadline - time.monotonic())))
                        check_state(record)
                except (IPCError, TaskStateUnavailable):
                    return True
                return False

            def inspect_threads(candidates, *, require_absent=False):
                unavailable = False
                workers = min(8, len(candidates))
                if not workers:
                    return False
                pending = set()
                submitted = 0

                def submit_next():
                    nonlocal submitted
                    # The native router can wait 10s for discovery clients before
                    # replying no-client-found. Leave response and snapshot time
                    # inside the same absolute operation deadline.
                    budget = remaining() * workers / max(workers, len(candidates) - submitted) * 2 / 3
                    host, sid = candidates[submitted]
                    submitted += 1
                    pending.add(audits.submit(inspect_thread, host, sid, budget, require_absent))

                for _ in range(workers):
                    submit_next()
                while pending:
                    done, _ = wait(pending, timeout=remaining(), return_when=FIRST_COMPLETED)
                    if not done:
                        raise TaskAuditIncomplete('Codex 任务核验超时，仍有会话未检查，请稍后重试')
                    pending.difference_update(done)
                    for future in done:
                        unavailable = future.result() or unavailable
                    for _ in done:
                        if submitted < len(candidates):
                            submit_next()
                return unavailable

            unavailable = inspect_threads(threads)
            if desktop_only and desktop_absent:
                # Absence has no live snapshot subscription. Recheck native
                # candidates immediately before the final lifecycle decision.
                native_threads = list(desktop_absent)
                desktop_absent.clear()
                unavailable = inspect_threads(native_threads) or unavailable
            if not unavailable and self.host == 'local' and getattr(ipc, 'hosted', False):
                if identifiers is None:
                    # A new root or attached thread was not in the first pass.
                    known = {sid for host, sid in threads if host == self.host}
                    latest = audits.submit(self.store.lifecycle_threads)
                    try:
                        if any(row['id'] not in known for row in latest.result(timeout=remaining())):
                            unavailable = True
                    except FutureTimeoutError as exc:
                        raise TaskAuditIncomplete('Codex 任务核验超时，仍有会话未检查，请稍后重试') from exc
                    except TaskAuditIncomplete:
                        raise
                    except Exception as exc:
                        metadata_error = exc
                # A previously unloaded chat may have opened during discovery,
                # history or metadata reads, even if no owner was followed.
                # Only confirm absence here, with the shorter discovery budget.
                absent = [key for key in threads if key[0] == self.host
                          and key not in followed and key not in desktop_absent]
                unavailable = inspect_threads(absent, require_absent=True) or unavailable
            remaining()
            check_submissions(final=True)
            with condition:
                if disconnected:
                    raise TaskStateUnavailable(unknown)
                for record in followed.values():
                    try:
                        check_state(record)
                    except TaskStateUnavailable:
                        unavailable = True
            if unavailable:
                raise TaskStateUnavailable(unknown)
            if metadata_error:
                raise TaskStateUnavailable('无法读取 Codex 桌面和 SSH 会话，请检查连接后重试') from metadata_error
            if desktop_only and sys.platform == 'win32':
                # The audit itself can be the first successful reconnect.
                return 'shared' if getattr(ipc, 'hosted', False) else 'direct'
        except TaskAuditIncomplete:
            # A stalled historical lookup must not conceal a busy snapshot
            # already delivered by another owner during this same audit.
            with condition:
                for record in followed.values():
                    try:
                        check_state(record)
                    except TaskStateUnavailable:
                        pass
            check_submissions()
            raise
        except IPCError as exc:
            raise TaskStateUnavailable(unknown) from exc
        finally:
            disconnect()
            ipc.close()
            audits.shutdown(wait=False, cancel_futures=True)

    def _access(self, origin, session=None):
        desktop = origin not in ('cli', 'ide') and not self.host.startswith('codex:')
        connected = bool(session and session.connected)
        desktop_controls = desktop or bool(connected and origin == 'ide' and session.runtime == 'desktop' and self.local)
        writable = desktop or connected
        reconnect = desktop or origin == 'ide' or origin == 'cli' and self.cli_sessions.available()
        cli_controls = connected and origin in ('cli', 'ide')
        goal = (self._goal_runtime_available()
                if not session or session.runtime != 'cli' else session.native_goal_supported is True)
        access = {'source': origin, 'runtime': (session.runtime if connected else None),
                'readOnly': not writable, 'canSend': writable, 'canInterrupt': writable,
                'canApprove': writable, 'canReconnect': reconnect,
                'canConfigure': desktop_controls, 'canChangePermissions': desktop or cli_controls,
                'canChangeModel': desktop or cli_controls,
                'canSelectSkills': desktop or cli_controls,
                'canUseModes': desktop or cli_controls,
                'canUseGoal': (desktop and self.host == 'local') or cli_controls and goal,
                'canUseSideChat': desktop_controls, 'canEditMessages': desktop_controls,
                'reason': None if reconnect else '未找到可用的 Codex CLI 后台服务或已安装的服务包；请先在电脑上安装或更新 Codex CLI，并运行一次。'}
        if session and session.desktop_stream_error:
            access.update({key: False for key in access if key.startswith('can')})
            access.update(readOnly=True, reason=session.desktop_stream_error)
        return access

    def _require_desktop_feature(self, thread_id):
        metadata = self.store.get(thread_id)
        if metadata.get('origin') == 'ide':
            session = self.session(thread_id, attach=False, background=True)
            if not self.local or not session.connected or session.runtime != 'desktop':
                raise ValueError('이 기능을 사용하려면 연결된 컴퓨터가 필요합니다 VS Code 원래 대화')
        elif metadata.get('origin') == 'cli':
            raise ValueError('이 기능을 원본에서 사용해 보세요. CLI 중간 작동。')

    def cli_network(self, thread_id, body=None, *, automatic=False, _waiting=None, _follow_account=False):
        from bridge.clients.codex.cli_session import _managed_cli
        from bridge.clients.codex.daemon_network import (inspect_proxy, configuration_stamp,
            graceful_restart_supported, system_proxy_user_layer, enable_system_proxy_following,
            native_recovery_target, daemon_version, CliProviderMismatch, file_auth_provider, AUTH_ENV_NAMES,
            automatic_proxy_update)
        from bridge.features.accounts.cli_sync import LocalCliSync
        from bridge.clients.codex.daemon_lifecycle import maintenance_lock
        from bridge.clients.codex.release import ReleaseNotSent
        from bridge.platforms.codex_daemon_env import read_daemon_environment, configuration_after_start
        from contextlib import closing
        from bridge.clients.codex.app_server import CodexAppServer
        import sys
        origin = self.store.get(thread_id).get('origin')
        if (self.host != 'local' and not self.host.startswith('codex:') or origin not in ('cli', 'ide')
                or _follow_account and origin != 'cli'):
            raise ValueError('로컬 컴퓨터만 지원 Codex CLI')
        if isinstance(body, dict) and body.get('action') == 'forcePreview' and set(body) == {'action'}:
            return self.cli_force.preview(thread_id)
        if isinstance(body, dict) and body.get('action') == 'force':
            if (set(body) != {'action', 'confirmed', 'generation', 'operationId', 'requestId'}
                    or body['confirmed'] is not True or not isinstance(body['generation'], str)
                    or not isinstance(body['requestId'], str)
                    or body['operationId'] is not None and not isinstance(body['operationId'], str)):
                raise ValueError('강제 종료 범위를 미리 보고 확인하세요.')
            return self.cli_force.execute(thread_id, body['requestId'], body['generation'], operation=body['operationId'])
        if isinstance(body, dict) and body.get('action') == 'reconnect':
            if (set(body) != {'action', 'confirmed', 'generation', 'requestId'} or body['confirmed'] is not True
                    or not isinstance(body['generation'], str) or not isinstance(body['requestId'], str)):
                raise ValueError('현재 저장된 것을 다시 연결하려면 확인하고 확인하세요. CLI 대화')
            return self.cli_force.reconnect(thread_id, body['requestId'], body['generation'])
        if sys.platform not in ('darwin', 'linux', 'win32'):
            if body is not None:
                raise ValueError('컴퓨터에서 이 플랫폼을 정상적으로 다시 시작하십시오. CLI 제공하다')
            return {'canRecover': False, 'message': '컴퓨터에서 이 플랫폼을 정상적으로 다시 시작하십시오. CLI 제공하다'}
        cli = self.cli_sessions
        if _follow_account and (cli.alias is not None or cli.home.resolve() != self.accounts.home.resolve()):
            raise IPCError('현재 CLI 계정이 이 구성에 속하지 않습니다. 작업이 전송되지 않았습니다。')
        if isinstance(body, dict) and set(body) == {'action', 'operationId'} and body['action'] in ('status', 'cancel'):
            with self.cli_maintenance.lock:
                record = self._cli_recovery_record()
                if body['action'] == 'status':
                    forced = self.cli_force.status(thread_id, body['operationId'])
                    if forced is not None:
                        return forced
                if (record.get('purpose') != 'recovery' or record.get('operationId') != body['operationId']
                        or record.get('threadId') != thread_id or record.get('host') != self.host
                        or record.get('home') != str(cli.home.resolve())):
                    raise ValueError('복원 요청이 변경되었습니다. 다시 확인해 주세요.')
                if body['action'] == 'cancel':
                    if record['phase'] != 'waiting':
                        raise ValueError('복구가 시작 또는 종료되었으므로 취소할 수 없습니다.')
                    record['phase'] = 'cancelled'
                    private_json(self.data_dir/'cli-daemon-recovery.json', record)
                    self.cli_maintenance.cancel()
                return self.cli_maintenance.status(record)
        if body is None and not automatic:
            record = self._cli_recovery_record()
            if (record.get('purpose') == 'recovery' and record.get('phase') == 'waiting'
                    and record.get('host') == self.host and record.get('home') == str(cli.home.resolve())):
                return self.cli_maintenance.status(record)
        confirmation = isinstance(body, dict) and body.get('confirmed') is True
        home_lock = maintenance_lock(cli.home) if confirmation else nullcontext()
        with self.accounts.gate, cli.start_lock, home_lock:
            recovery = self._cli_recovery_record()
            if recovery.get('unresolvedResume'):
                if body is not None:
                    raise ValueError('이전의 CLI 연결 결과는 아직 알려지지 않았습니다. 저장된 상태에서 연결을 다시 확인하고 명확하게 확인해주세요.。')
                return (dict(self.cli_force.reconnect_preview(thread_id), maintenancePending=True)
                        if not automatic else {'canRecover': False, 'requiresConfirmation': True,
                        'maintenancePending': True, 'message': '이전의 CLI 연결 결과는 아직 알 수 없습니다. 다시 연결하려면 명확하게 확인하고 확인하세요.。'})
            maintenance = recovery.get('purpose') == 'recovery'
            waiting = maintenance and recovery.get('phase') == 'waiting'
            if maintenance and (recovery['host'] != self.host or recovery['home'] != str(cli.home.resolve())):
                raise ValueError('CLI 복구 레코드가 이 구성에 속하지 않으며 서비스가 종료되지 않았습니다.')
            if (_waiting is None and maintenance and body == recovery['confirmation']
                    and thread_id == recovery['threadId']):
                with self.cli_maintenance.lock:
                    recovery = self._cli_recovery_record()
                    if recovery['phase'] == 'waiting':
                        if self.closed.is_set() or not self.observation_enabled():
                            raise ValueError('CLI 액세스가 비활성화되었거나 게이트웨이가 종료 중입니다.')
                        self._start_cli_maintenance(recovery)
                    return self.cli_maintenance.status(recovery)
            if waiting and _waiting is None:
                if body is not None:
                    raise ValueError('이 구성에는 이미 보류 중인 구성이 있습니다. CLI 복원하려면 먼저 요청을 검토하세요.')
                return self.cli_maintenance.status(recovery)
            if _waiting is not None and (not waiting or recovery['operationId'] != _waiting
                    or recovery['threadId'] != thread_id or recovery['confirmation'] != body
                    or self.released_cli.contains(thread_id) != recovery['wasReleased']
                    or self.closed.is_set() or not self.observation_enabled()):
                raise ValueError('대기기간 CLI 복구 요청 또는 구성이 변경되었으며 서비스가 종료되지 않았습니다.')
            executable = _managed_cli(cli.home)
            if executable is None:
                raise ValueError('현재 확인 불가 CLI 제공하다')
            if recovery.get('phase') == 'released':
                return {'canRecover': False, 'message': '이 구성은 정상적으로 출시되었습니다. 확인하고 다시 연결하려면 원래 세션을 계속하세요.。'}
            if recovery.get('phase') == 'resuming':
                target = recovery['providerTarget']
                message = '확인된 액세스 복원 결과는 확인 대기 중입니다. 반복되지 않을 것이다 resume 또는 공유 서비스 종료。'
                if target['before']['id'] == thread_id and not automatic:
                    identity = read_daemon_environment(cli.home, executable, ())[1]
                    if (hashlib.sha256(json.dumps(identity).encode()).hexdigest() != recovery.get('resumedGeneration')
                            or configuration_stamp(cli.home) != recovery['configuration']):
                        return {'canRecover': False, 'message': '기본 서비스 또는 대상 구성이 변경되었으며 원래 액세스 복구 결과를 여전히 확인해야 합니다. 중복은 없을 것입니다. resume。'}
                    with closing(CodexAppServer(cli.client.socket_path, cli=executable,
                                                client_name='codex-mobile-bridge-target-check')) as probe:
                        if Path(probe.connect()['codexHome']).resolve() != cli.home.resolve():
                            raise ValueError('기본 서비스는 이 구성에 속하지 않습니다.')
                        thread = probe.request('thread/read', {'threadId': thread_id, 'includeTurns': False}, replay_safe=True)['thread']
                        config = probe.request('config/read', {'includeLayers': False}, replay_safe=True)['config']
                        self._verify_cli_target(probe, config, target, cli, executable)
                    if (read_daemon_environment(cli.home, executable, ())[1] != identity
                            or configuration_stamp(cli.home) != recovery['configuration']):
                        raise ValueError('원래 서비스가 변경되었으며 원래 복구 결과를 여전히 확인해야 합니다. 중복은 없을 것입니다. resume。')
                    from bridge.features.sessions.identity import same_cwd
                    if thread.get('modelProvider') not in {
                            target['provider'], target['before']['modelProvider'], target.get('historicalProvider')}:
                        raise ValueError('원래 세션 기록 공급자의 신원이 변경되었으며 복구 결과는 여전히 확인해야 합니다.')
                    persisted = cli.persisted_identity(thread)
                    applied = (target['provider'] != target['before']['modelProvider'] or
                               recovery.get('resumeWasCold') and thread.get('status', {}).get('type') in ('idle', 'active'))
                    if (applied and thread.get('id') == thread_id and persisted['modelProvider'] == target['provider']
                            and same_cwd(thread.get('cwd'), target['before']['cwd'], os.name == 'nt')):
                        recovery.update(phase='complete', providerPhase='checkedUnknown', resumeReceipt='unknown')
                        private_json(self.data_dir / 'cli-daemon-recovery.json', recovery)
                        message = '当前线程状态和目标配置已核验，原 resume 回执仍未知；不会重放。若连接订阅待核对，请先从 CLI 面板核验或释放。'
                return {'canRecover': False, 'requiresConfirmation': True,
                        'maintenancePending': automatic and target['before']['id'] == thread_id,
                        'message': message}
            if recovery.get('phase') == 'configuringUnknown':
                message = '시스템 에이전트는 확인 대기 중인 설정의 쓰기 결과를 따릅니다. 설정을 재생하거나 종료하지 않습니다. CLI 제공하다。'
                if not automatic:
                    with closing(CodexAppServer(cli.client.socket_path, cli=executable,
                                                client_name='codex-mobile-bridge-network-check')) as probe:
                        probe.connect()
                        snapshot = probe.request('config/read', {'includeLayers': True}, replay_safe=True)
                        layer = system_proxy_user_layer(snapshot, cli.home)
                        if (layer['config'].get('features') or {}).get('respect_system_proxy') is True:
                            recovery['phase'] = 'complete'
                            private_json(self.data_dir / 'cli-daemon-recovery.json', recovery)
                            message = '系统代理跟随设置已确认保存，CLI 服务尚未恢复；请重新检查网络并确认恢复。'
                return {'canRecover': False,
                        'requiresConfirmation': True, 'message': message}
            if recovery.get('phase') in ('draining', 'stopped', 'starting'):
                pending_message = '此前 CLI 服务正在排空或等待接续，请检查 CLI 网络；不会重复请求退出'
                if automatic:
                    return {'canRecover': False, 'requiresConfirmation': True,
                            'maintenancePending': True, 'message': pending_message}
                resume_stamp = hashlib.sha256(json.dumps(recovery, sort_keys=True).encode()).hexdigest()
                if body is not None:
                    if body != {'confirmed': True, 'generation': resume_stamp}:
                        raise ValueError('복구 상태가 변경되었습니다. 다시 확인해 주세요.')
                    if self._resume_cli_recovery(cli, executable, recovery):
                        return {'recovered': True, 'connected': False}
                else:
                    status = maintenance_daemon_status(cli, recovery)
                    if status == 'running':
                        try:
                            self._resume_cli_recovery(cli, executable, recovery, check_only=True)
                        except (ValueError, OSError, AppServerError) as error:
                            return {'canRecover': False, 'message': str(error)}
                        if recovery['phase'] == 'complete':
                            return {'canRecover': False, 'recovered': True,
                                    'message': 'CLI 서비스 복구가 확인되었습니다. 원래 세션을 계속하세요. 세션이 시작되지 않았는지 또는 재생 작업이 수행되고 있는지 확인하십시오.。'}
                    can_resume = (status == 'stopped' and recovery['phase'] != 'starting'
                                  and bool(cli.recovery_environment))
                    return {'canRecover': can_resume, 'generation': resume_stamp, 'message':
                            '기존 CLI 종료되었습니다. 이 공유 서비스를 복원하기 전에 복구 기간 동안 다른 클라이언트가 더 이상 작업을 시작하지 않는지 확인하십시오.。' if can_resume else pending_message}
            if _follow_account:
                generation = read_daemon_environment(cli.home, executable, ())[1]
                updates, stamp = {}, 'account'
            else:
                generation, updates, stamp = inspect_proxy(cli.home, executable)
            configuration = configuration_stamp(cli.home)
            generation_key = hashlib.sha256(json.dumps(generation).encode()).hexdigest()
            if _waiting is not None and (recovery['generation'] != generation_key or recovery['configuration'] != configuration):
                raise ValueError('等待期间原生服务或配置已变化，未退出服务')
            follow_system_proxy = bool(updates) and sys.platform == 'darwin'
            baseline = cli.configuration_stamp
            if _follow_account and cli.configuration_generation not in (None, generation_key):
                baseline = None
            configuration_changed = (configuration != baseline
                if baseline is not None else configuration_after_start(cli.home, generation))
            plan, target, original, target_thread = None, None, None, None
            auto_proxy = None
            if not automatic or _follow_account:
                try:
                    with closing(CodexAppServer(cli.client.socket_path, cli=executable,
                                                client_name='codex-mobile-bridge-target-check')) as probe:
                        runtime_info = probe.connect()
                        if Path(runtime_info['codexHome']).resolve() != cli.home.resolve():
                            raise ValueError('기본 서비스는 이 구성에 속하지 않으며 서비스가 복원되지 않았습니다.')
                        before = probe.request('thread/read', {'threadId': thread_id, 'includeTurns': False}, replay_safe=True)['thread']
                        snapshot = probe.request('config/read', {'includeLayers': True, 'cwd': before.get('cwd')}, replay_safe=True)
                        config = snapshot['config']
                    if (not isinstance(config, dict) or before.get('id') != thread_id
                            or not before.get('cwd') or not before.get('modelProvider')):
                        raise ValueError('원래 세션 ID를 확인할 수 없어 서비스가 복원되지 않았습니다.')
                    historical_provider = before['modelProvider']
                    target_thread = cli.persisted_identity(before)
                except (AppServerError, ValueError, OSError, KeyError, TypeError) as error:
                    if _follow_account and configuration_changed:
                        raise IPCError('CLI 액세스가 변경되었지만 현재 기본 구성 및 세션을 확인할 수 없습니다. 작업이 전송되지 않았습니다。') from error
                    raise
                if _waiting is not None and target_thread != recovery['targetThread']:
                    raise ValueError('恢复目标的会话身份已变化，未恢复服务')
                before = {**before, **target_thread}
                names = {*AUTH_ENV_NAMES, 'CODEX_SQLITE_HOME', 'NO_PROXY', 'no_proxy'}
                if not updates:
                    from bridge.clients.codex.daemon_network import PROXY_NAMES
                    names.update(PROXY_NAMES)
                for provider in {*((config.get('model_providers') or {}).keys()), before['modelProvider'], config.get('model_provider') or 'openai'}:
                    names.update(cli._required_model_environment(config, provider))
                try:
                    original, identity = read_daemon_environment(cli.home, executable, names)
                    if identity != generation:
                        raise ValueError('原生服务已变化，请重新检查')
                except (ValueError, OSError) as error:
                    if _follow_account and configuration_changed:
                        raise IPCError('CLI 접근 권한이 변경되었으나, 동일 세대의 네이티브 서비스는 확인할 수 없습니다. 작업이 전송되지 않았습니다。') from error
                    raise
                sync = LocalCliSync(self)
                try:
                    target = sync.recovery_target(config)
                    if target is None:
                        target = native_recovery_target(cli.home, config, before['modelProvider'], original, snapshot.get('layers') or [])
                except (ValueError, OSError) as error:
                    if _follow_account and configuration_changed:
                        raise IPCError('현재 CLI 액세스 변경사항이 아직 확인되지 않았습니다. 이 작업은 전송되지 않았습니다.。' + str(error)) from error
                    raise
                provider = before['modelProvider'] if before['modelProvider'] in target['aliases'] else target['provider']
                if (daemon_version(runtime_info) in ('0.167.0', '0.167.0-alpha.3.2')
                        and target['provider'] != before['modelProvider']):
                    error = CliProviderMismatch(before['modelProvider'], target['provider'])
                    if _follow_account or body is not None:
                        raise error
                    return {'canRecover': False, **error.details, 'message': str(error)}
                if (_follow_account and self.host == 'local' and cli.home.resolve() == self.codex_home.resolve()
                        and sys.platform in ('darwin', 'win32')):
                    desired = ({**original, **target['environment']}
                               if configuration_changed or provider != before['modelProvider'] else original)
                    auto_proxy, updates = automatic_proxy_update(config, provider, original, desired)
                    if updates:
                        stamp = hashlib.sha256(json.dumps([stamp, updates], sort_keys=True).encode()).hexdigest()
                if _follow_account and configuration_changed and provider == before['modelProvider']:
                    try:
                        route_changed = (configuration['config.toml'] != baseline['config.toml']
                            if baseline is not None else configuration_after_start(cli.home, generation, files=('config.toml',)))
                        if not route_changed and not target.get('unknownAuthSource'):
                            with closing(CodexAppServer(cli.client.socket_path, cli=executable,
                                                        client_name='codex-mobile-bridge-auth-check')) as probe:
                                if Path(probe.connect()['codexHome']).resolve() != cli.home.resolve():
                                    raise ValueError('기본 서비스는 이 구성에 속하지 않습니다.')
                                matched = sync.current_file_auth_matches(probe, target)
                            if (matched is True or matched is None and not file_auth_provider(config, provider)):
                                if (configuration_stamp(cli.home) != configuration
                                        or read_daemon_environment(cli.home, executable, ())[1] != generation):
                                    raise ValueError('계정 확인 중에 기본 구성이 변경되어 세션이 계속되지 않았습니다.')
                                cli.configuration_stamp = configuration
                                cli.configuration_generation = generation_key
                                if not auto_proxy:
                                    return {'canRecover': False, 'followed': True}
                                configuration_changed = False
                    except (ValueError, OSError, AppServerError, KeyError, TypeError) as error:
                        # File age is sufficient evidence of drift on a fresh gateway.
                        # A failed native probe must not fall back to sending with the old cache.
                        raise IPCError('无法核验此配置的原生认证缓存；操作未发送。') from error
                if configuration_changed or provider != before['modelProvider']:
                    if target.get('unknownAuthSource'):
                        error = '当前原生认证存储不是已核验的 file 来源，无法确认新账号；请在原工具核验认证来源。'
                        raise (IPCError if _follow_account else ValueError)(error)
                    if (_follow_account and not target.get('accountId') and file_auth_provider(config, provider)
                            and (target.get('kind') is None or any(original.get(name) for name in ('CODEX_API_KEY', 'CODEX_ACCESS_TOKEN')))):
                        raise IPCError('이 CLI 파일 인증이나 네이티브 주입 소스가 확인되지 않았습니다. 먼저 원래 클라이언트에서 동기화하십시오. 이 작업은 전송되지 않았습니다.。')
                    if (_follow_account and target.get('kind') in ('api', 'chatgpt')
                            and sync.file_auth_identity(target['kind']) is None):
                        raise IPCError('이 구성의 기본 인증 파일은 확인되지 않았습니다. 이 작업은 전송되지 않았습니다.。')
                    plan = {key: target.get(key) for key in ('accountId', 'identity', 'external', 'kind')}
                    plan.update(provider=provider, before=target_thread)
                    plan['historicalProvider'] = historical_provider
                    follow_system_proxy = False  # Adopting native auth/config never rewrites those files.
            preview_salt = (recovery['previewSalt'] if _waiting is not None else recovery['operationId']
                            if maintenance and recovery['phase'] in ('cancelled', 'failed') else None)
            stamp = hashlib.sha256(json.dumps([stamp, generation_key, configuration, follow_system_proxy, target_thread, plan,
                target.get('identity') if target else None, preview_salt], sort_keys=True).encode()).hexdigest()
            if _waiting is not None and recovery.get('followProxy') and body != {'confirmed': True, 'generation': stamp}:
                raise ValueError('대기기간 동안 현재 시스템 에이전트가 변경되었습니다. 세션을 다시 계속하십시오. 서비스가 종료되지 않았습니다.')
            if not updates and not configuration_changed and plan is None:
                if automatic:
                    cli.configuration_stamp = configuration
                    cli.configuration_generation = generation_key
                if _follow_account and _waiting is not None:
                    return {'followed': True}
                if body is not None:
                    raise ValueError('네트워크 상태가 변경되었습니다. 다시 확인해 주세요.')
                return {'canRecover': False, 'message': "복구 가능한 로컬 프록시 오류가 발견되지 않았습니다."}
            message = ('原 CLI 使用的本机代理已失效，当前系统代理可用。' if updates else
                       'CLI 认证或配置已变化，需要核对共享服务后恢复。')
            if plan:
                message += ('按此 home 当前原生配置继续本会话；不修改其 auth/config。' if plan.get('external') else
                            '이것을 사용 home 현재 선택 및 검증됨 CLI 이 세션을 계속하려면 로그인하세요.。')
                if plan['provider'] != plan['before']['modelProvider']:
                    message += ('本次只将此会话从 ' + plan['before']['modelProvider'] + ' 改为 ' + plan['provider'] +
                                '，保留会话 ID、历史和工作目录；之后的历史会由目标接入处理。')
            if follow_system_proxy:
                message += ('恢复时会在此 CODEX_HOME 的 CLI 用户配置中保存 features.respect_system_proxy=true，'
                            '使使用此配置的其他客户端今后加载的会话也跟随系统代理；不修改系统代理。')
            if _follow_account and body is None:
                if not graceful_restart_supported(runtime_info):
                    raise IPCError('현재 CLI 버전의 정상적인 재구축 능력은 검증되지 않았습니다. 원래 클라이언트에서 계정을 동기화해 주세요。')
                self._check_windows_cli_drain(cli, executable, generation)
                confirmation = {'confirmed': True, 'generation': stamp}
                message = ('正在等待此配置的任务安全结束，以采用当前系统代理。' if auto_proxy else
                           '正在等待此配置的任务安全结束，以同步当前原生 CLI 接入。')
                return self._queue_cli_maintenance(target_thread, confirmation, generation_key, configuration,
                    preview_salt, message, follow_account=True, follow_proxy=bool(auto_proxy))
            if automatic and not _follow_account:
                return {'canRecover': False, 'requiresConfirmation': True,
                        'message': message + '세션 메뉴에서 확인해주세요. CLI 네트워크를 구축하고 복구를 확인합니다. 공유 서비스가 자동으로 종료되지 않습니다。'}
            if body is not None and body != {'confirmed': True, 'generation': stamp}:
                raise ValueError('복구 대상이나 네트워크 상태가 변경되었습니다. 다시 확인해 주세요.')
            try:
                live = self.live.get(thread_id)
                if live and live.desktop_owner_probe == 'found':
                    raise ValueError('현재 세션은 다음으로 구성됩니다. Codex App 잡고 있다')
                with closing(CodexAppServer(cli.client.socket_path, cli=executable,
                                            client_name='codex-mobile-bridge-network-check')) as probe:
                    info = probe.connect()
                    if not graceful_restart_supported(info):
                        raise ValueError('현재 CLI 해당 버전은 아직 안전한 비우기 기능을 검증하지 않았습니다. 계속하려면 컴퓨터를 정상적으로 다시 시작하십시오.')
                    self._check_windows_cli_drain(cli, executable, generation)
                    LocalCliSync.check_idle_daemon(probe, cli.home)
                    if body is not None or follow_system_proxy:
                        snapshot = probe.request('config/read', {'includeLayers': follow_system_proxy}, replay_safe=True)
                        config = snapshot['config']
                        if follow_system_proxy:
                            layer = system_proxy_user_layer(snapshot, cli.home)
                if (cli.attaching or any(cli.requests.values()) or
                        any(row.get('cleanupOnly') for row in cli.metadata.values()) or
                        any(row.get('status') in ('queued', 'unknown') for row in self.submissions.values())):
                    raise CliTasksPending('현재 구성된 보류 중인 확인 또는 보류 중인 전송 작업을 먼저 처리하십시오.')
            except CliTasksPending as error:
                if _waiting is not None:
                    raise
                message += ' 이 구성의 모든 작업이 안전하게 종료될 때까지 기다립니다.。' + str(error)
                if body is None:
                    return {'canRecover': True, 'willWait': True, 'generation': stamp, 'message': message}
                return self._queue_cli_maintenance(target_thread, body, generation_key, configuration, preview_salt, message)
            except ValueError as error:
                if body is not None:
                    raise
                return {'canRecover': False, 'message': message + str(error)}
            if body is None:
                return {'canRecover': True, 'generation': stamp, 'message': message}
            # Preserve credentials and provider routing from this exact process, even
            # when the gateway was launched with a different shell environment.
            original, identity = read_daemon_environment(cli.home, executable, names)
            if identity != generation:
                raise ValueError('原生服务已变化，请重新检查')
            if configuration_stamp(cli.home) != configuration:
                raise ValueError('CLI 인증 또는 구성을 업데이트하는 중입니다. 나중에 계속하십시오. 서비스가 다시 시작되지 않았습니다.')
            if self.closed.is_set() or not self.observation_enabled():
                raise ValueError('CLI 액세스가 비활성화되었거나 게이트웨이가 종료되고 서비스가 종료되지 않았습니다.')
            preserved = {name: original.get(name) for name in names}
            if target and (not auto_proxy or plan):
                preserved.update(target['environment'])
            if auto_proxy:
                for name in updates:
                    preserved.pop(name, None)  # The verified replacement wins over the original pair.
            setting_saved = False
            setting_dispatched = False
            receipt = maintenance_receipt(recovery) if _waiting is not None else {}
            def before_setting_write():
                nonlocal setting_dispatched
                if _waiting is not None:
                    self._verify_cli_recovery_thread(probe, cli, target_thread)
                with self.cli_maintenance.lock:
                    self._verify_cli_waiting_dispatch(_waiting)
                    if (read_daemon_environment(cli.home, executable, ())[1] != generation
                            or configuration_stamp(cli.home) != configuration):
                        raise ValueError('기본 서비스 또는 구성이 변경되었으며 프록시 설정이 저장되지 않았습니다.')
                    private_json(self.data_dir / 'cli-daemon-recovery.json', {
                        **receipt, 'phase': 'configuringUnknown', 'generation': generation_key})
                    setting_dispatched = True
            try:
                if follow_system_proxy:
                    with closing(CodexAppServer(cli.client.socket_path, cli=executable,
                                                client_name='codex-mobile-bridge-network-setting')) as probe:
                        if Path(probe.connect()['codexHome']).resolve() != cli.home.resolve():
                            raise ValueError('기본 서비스가 이 구성에 속하지 않으며 프록시 설정이 저장되지 않습니다.')
                        setting_saved = enable_system_proxy_following(probe, cli.home,
                            expected_version=layer['version'], before_write=before_setting_write)
                    if setting_dispatched and _waiting is None:
                        private_json(self.data_dir / 'cli-daemon-recovery.json', recovery)
                    after = configuration_stamp(cli.home)
                    if after['auth.json'] != configuration['auth.json']:
                        raise ValueError('CLI 인증이 업데이트 중입니다. 나중에 다시 확인하세요. 서비스가 다시 시작되지 않았습니다.')
                    configuration = after
                self._drain_cli_daemon(cli, executable, generation, configuration, updates,
                                       preserved, follow_system_proxy=follow_system_proxy, provider_plan=plan,
                                       waiting_operation=_waiting, setting_verified=setting_saved,
                                       auto_proxy=auto_proxy)
                if self.closed.is_set() or not self.observation_enabled():
                    raise ValueError('CLI 정상적으로 종료되었습니다. 액세스가 비활성화되었거나 폐쇄되었으며 서비스가 다시 시작되지 않았습니다.')
                self._resume_cli_recovery(cli, executable, self._cli_recovery_record())
            except Exception as error:
                if (isinstance(error, ReleaseNotSent) and isinstance(error.__cause__, CliTasksPending)
                        and not setting_dispatched and not setting_saved):
                    if _waiting is not None:
                        raise error.__cause__
                    message += ' 이 구성의 모든 작업이 안전하게 종료될 때까지 기다립니다.。' + str(error)
                    return self._queue_cli_maintenance(target_thread, body, generation_key, configuration, preview_salt, message)
                if getattr(error, 'system_proxy_unknown', False):
                    private_json(self.data_dir / 'cli-daemon-recovery.json', {
                        **receipt, 'phase': 'configuringUnknown', 'generation': generation_key})
                    raise ValueError('系统代理跟随设置的写入结果待核对；未请求退出服务，不会自动重放设置。') from error
                if setting_saved or getattr(error, 'system_proxy_saved', False):
                    raise ValueError('系统代理跟随设置已保存，CLI 服务尚未恢复：' + str(error)) from error
                if setting_dispatched:
                    private_json(self.data_dir / 'cli-daemon-recovery.json', recovery)
                raise
        if self.closed.is_set() or not self.observation_enabled():
            raise ValueError('액세스가 비활성화되었거나 닫혔으며 세션이 다시 연결되지 않았습니다.')
        if plan:
            session = self._activate_cli_recovery(thread_id, plan)
        elif _waiting is not None:
            session = self.activate(thread_id, _expected_cli=target_thread)
        else:
            session = self.activate(thread_id)
        return {'connected': session.connected}

    def _queue_cli_maintenance(self, target_thread, body, generation, configuration, preview_salt, message, *,
                               follow_account=False, follow_proxy=False):
        if self.closed.is_set() or not self.observation_enabled():
            raise ValueError('CLI 액세스가 비활성화되었거나 게이트웨이가 종료 중입니다.')
        record = {'purpose': 'recovery', 'phase': 'waiting', 'operationId': str(uuid.uuid4()),
                  'threadId': target_thread['id'], 'targetThread': target_thread,
                  'host': self.host, 'home': str(self.cli_sessions.home.resolve()),
                  'confirmation': body, 'generation': generation, 'configuration': configuration,
                  'previewSalt': preview_salt, 'message': message,
                  'wasReleased': self.released_cli.contains(target_thread['id']), 'followAccount': follow_account}
        if follow_proxy:
            record['followProxy'] = True
        with self.cli_maintenance.lock:
            private_json(self.data_dir/'cli-daemon-recovery.json', record)
            self._start_cli_maintenance(record)
            return self.cli_maintenance.status(record)

    def _verify_cli_waiting_dispatch(self, operation_id, *, setting_verified=False):
        if operation_id is None:
            return
        current = self._cli_recovery_record()
        phase = 'configuringUnknown' if setting_verified else 'waiting'
        if (current.get('operationId') != operation_id or current.get('phase') != phase
                or self.closed.is_set() or not self.observation_enabled()):
            raise ValueError('恢复已取消或接入已停用，未发起下一步操作')

    @staticmethod
    def _verify_cli_recovery_thread(probe, cli, target):
        thread = probe.request('thread/read', {'threadId': target['id'], 'includeTurns': False}, replay_safe=True)['thread']
        if cli.persisted_identity(thread) != target:
            raise ValueError('恢复目标的会话身份已变化，未派发维护操作')

    def _start_cli_maintenance(self, record):
        identifier, thread = record['operationId'], record['threadId']
        def finish(result, error):
            with self.accounts.gate, self.cli_sessions.start_lock, self.cli_maintenance.lock:
                current = self._cli_recovery_record()
                if (current.get('operationId') != identifier or current.get('phase') == 'cancelled'
                        or self.closed.is_set()):
                    return
                if error is not None:
                    if current['phase'] == 'waiting':
                        current['phase'] = 'failed'
                    current['maintenanceError'] = (str(error) if isinstance(error, (ValueError, IPCError))
                                                   else 'CLI 복원에 실패했습니다. 다시 확인하세요. 작업이 자동으로 재생되지 않습니다.。')
                else:
                    current['maintenanceResult'] = result
                private_json(self.data_dir/'cli-daemon-recovery.json', current)
        self.cli_maintenance.start(identifier,
            lambda: self._attempt_cli_maintenance(thread, record['confirmation'], identifier, record.get('followAccount', False)), finish)

    def _attempt_cli_maintenance(self, thread, confirmation, identifier, follow_account):
        with self.entry_gate if self.entry_gate is not None else nullcontext(), self.accounts.gate:
            self.accounts.check_ready()
            result = self.cli_network(thread, confirmation, _waiting=identifier, _follow_account=follow_account)
            if not follow_account or not result.get('followed'):
                return result
            with self.cli_maintenance.lock:
                self._verify_cli_waiting_dispatch(identifier)
                record = self._cli_recovery_record()
                record['phase'] = 'complete'
                private_json(self.data_dir/'cli-daemon-recovery.json', record)
            return {'connected': self.activate(thread, _expected_cli=record['targetThread']).connected}

    def _completed_cli_release(self, thread_id, record):
        """Recognize a completed release, never an unfinished network recovery."""
        if record.get('purpose') == 'release':
            try:
                uuid.UUID(record['operationId'])
                identity = record['releasedThread']
                return (record.get('phase') == 'released' and bool(identity.get('id'))
                        and bool(identity.get('cwd')) and bool(identity.get('modelProvider'))
                        and record['releaseKey'] in record['connections'])
            except (ValueError, KeyError, TypeError):
                return False
        # Exact legacy .8 single-connection format. A natural thread unload has
        # a different receipt and cannot prove this shared daemon was stopped.
        if (set(record) != {'generation', 'phase', 'configuration', 'connections'} or
                record['phase'] != 'stopped' or len(record['connections']) != 1):
            return False
        directory = self.data_dir
        if self.host.startswith('codex:') and directory.parent.name == 'codex-entries':
            directory = directory.parent.parent
        try:
            jobs = json.loads((directory/'cli-release-operations.json').read_text())
            for identifier, job in jobs.items():
                uuid.UUID(identifier)
                if (job.get('id') != identifier or job.get('mode') != 'unload' or
                        job.get('connections') != record['connections'] or len(job.get('results', [])) != 1):
                    continue
                row = job['results'][0]
                if (row.get('key') == record['connections'][0] and row.get('sessionId')
                        and row.get('host') == self.host and row.get('provider') == 'codex'
                        and row.get('status') == 'released'
                        and row.get('notice') in (
                            '已正常退出此配置的共享 CLI 服务，原生占用已释放',
                            '이 구성에 대한 공유가 정상적으로 종료되었습니다. CLI 서비스, ​​네이티브 직업이 출시되었습니다')):
                    saved = self.cli_sessions.store.get(row['sessionId'])
                    record.update(purpose='release', phase='released', operationId=identifier,
                        releaseKey=row['key'], releasedThread={'id': row['sessionId'], 'cwd': saved['cwd'],
                                                             'modelProvider': saved['model_provider']})
                    private_json(self.data_dir/'cli-daemon-recovery.json', record)
                    return True
        except (OSError, ValueError, KeyError, TypeError):
            pass
        return False

    def _continue_released_cli(self, cli, executable, record, thread_id, *, fresh_continuation=False):
        from bridge.clients.codex.daemon_network import configuration_stamp, native_recovery_target, file_auth_provider, AUTH_ENV_NAMES, PROXY_NAMES
        from bridge.features.accounts.cli_sync import LocalCliSync
        from bridge.features.endpoints.registry import load_toml
        configuration = configuration_stamp(cli.home)
        changed = configuration != record['configuration']
        saved = cli.store.get(record['releasedThread']['id'])
        if {'id': saved['id'], 'cwd': saved['cwd'], 'modelProvider': saved['model_provider']} != record['releasedThread']:
            raise ValueError('릴리스 후 원래 세션 ID가 변경되었습니다. 다시 확인하세요. 시작되지 않음 CLI')
        saved = cli.store.get(thread_id)
        status = maintenance_daemon_status(cli, record)
        if status == 'stopped' or changed:
            path = cli.home/'config.toml'
            config = load_toml(path.read_text(encoding='utf-8') if path.exists() else '')
            previous = cli.recovery_environment
            known = previous and previous['generation'] == record['generation']
            values = dict(previous['preserved']) if known else {}
            native = native_recovery_target(cli.home, config, saved['model_provider'], values)
            sync = LocalCliSync(self)
            selected = sync.recovery_target(config)
            target = selected or native
            if changed or fresh_continuation and not known:
                effective = {**config, **((config.get('profiles') or {}).get(config.get('profile')) or {})}
                if target['provider'] != saved['model_provider']:
                    raise ValueError('출시 후 현재 공급자가 원래 세션과 다르며 서비스가 시작되지 않습니다.')
                if (target.get('unknownAuthSource') or target.get('kind') not in ('api', 'chatgpt')
                        or not file_auth_provider(effective, target['provider'])
                        or sync.file_auth_identity(target['kind']) is None):
                    raise ValueError('释放后的当前 CLI 配置或认证尚未核验；未沿用旧环境，未启动服务')
                record = {**record, 'releasedConfiguration': record['configuration'], 'configuration': configuration,
                          'releasedAuth': {'provider': target['provider'], 'kind': target['kind'], 'cwd': saved['cwd']}}
                if not known:
                    values = dict.fromkeys((*AUTH_ENV_NAMES, *PROXY_NAMES, 'NO_PROXY', 'no_proxy'))
                values.update(native['environment'])
            elif not known and selected is None:
                raise ValueError('此前 CLI 进程环境已不可核验，请在原客户端核验接入并正常启动；不会借用网关环境')
            if saved['model_provider'] not in target['aliases']:
                raise ValueError('현재 선택됨 CLI 액세스가 원래 세션 공급자와 다릅니다. 확인하세요. CLI 네트워크이며 명시적으로 확인되었습니다. 세션이 마이그레이션되지 않았습니다.')
            if selected:
                values.update(native['environment'])
                values.update(selected['environment'])
            if not known:
                values['CODEX_SQLITE_HOME'] = None
            if status == 'stopped':
                cli.recovery_environment = {'generation': record['generation'], 'updates': {}, 'preserved': values}
        self._resume_cli_recovery(cli, executable, record)

    def _recover_cli_environment(self, thread_id, *, defer_start=False, follow_account=False):
        """Keep environment diagnostics advisory; an unfinished drain stays blocked."""
        from bridge.clients.codex.cli_session import CliSessions, _managed_cli, _local_cli
        from bridge.clients.codex.daemon_lifecycle import maintenance_lock
        from bridge.clients.codex.daemon_network import configuration_stamp
        from bridge.platforms.codex_daemon_env import DaemonEnvironmentUnavailable
        cli = self.cli_sessions
        record = self._cli_recovery_record()
        if self.cli_scope.target is not None:
            if record.get('targetGeneration') and record.get('phase') in ('waiting', 'draining'):
                raise IPCError('目标 CLI 正在等待释放或退出待核验；请取消等待、检查结果或明确强制释放，操作未发送。')
            # The target's later explicit cold start uses only its own home
            # and login environment; local account/proxy recovery never runs.
            return
        if record.get('unresolvedResume'):
            raise IPCError('以前的 CLI 接续结果仍未知；请检查并明确确认从保存状态重新连接，操作未发送。')
        release_candidate = (isinstance(cli, CliSessions) and cli.alias is None and
                (self.host == 'local' or self.host.startswith('codex:')) and
                record.get('phase') in ('released', 'stopped'))
        if release_candidate:
            try:
                with self.accounts.gate, cli.start_lock:
                    record = self._cli_recovery_record()
                    if self._completed_cli_release(thread_id, record):
                        if defer_start:
                            return False
                        executable = _managed_cli(cli.home)
                        if executable is None and cli.allow_installed_runtime:
                            executable = _local_cli(cli.home, cli.configured_cli)
                        if executable is None:
                            raise ValueError('출시된 것을 확인할 수 없습니다 CLI 구성요소 실행')
                        with maintenance_lock(cli.home):
                            self._continue_released_cli(cli, executable, record, thread_id)
                        return
            except (ValueError, OSError, KeyError, AppServerError) as error:
                raise IPCError('已释放的 CLI 尚未重新连接：' + str(error)) from error
        if record.get('phase') == 'released':
            raise IPCError('출시된 CLI 영수증이 아직 현재 세션과 일치하지 않습니다. 먼저 원본 릴리스 결과를 확인하세요. 서비스가 시작되지 않았습니다.')
        pending_phases = ('waiting', 'draining', 'stopped', 'starting')
        pending = (record.get('phase') in pending_phases or
                   record.get('phase') == 'resuming' and record['providerTarget']['before']['id'] == thread_id)
        if (not isinstance(cli, CliSessions) or cli.alias is not None or
                not (self.host == 'local' or self.host.startswith('codex:'))):
            return
        if _managed_cli(cli.home) is None:
            if pending or record.get('phase') in ('resuming', 'configuringUnknown'):
                raise IPCError('CLI 服务恢复结果尚未核对且运行组件不可用；操作未发送，不会跳过待核验回执。')
            return
        if not Path(cli.client.socket_path).exists() and not pending:
            return
        follow_account = (follow_account and sys.platform in ('darwin', 'linux', 'win32')
                          and self.store.get(thread_id).get('origin') == 'cli')
        known_drift = (follow_account and cli.configuration_stamp is not None
                       and configuration_stamp(cli.home) != cli.configuration_stamp)
        if not pending and not follow_account:
            self._verify_cli_file_auth(thread_id)
        try:
            result = (self.cli_network(thread_id, automatic=True, _follow_account=True) if follow_account
                      else self.cli_network(thread_id, automatic=True))
            pending = pending or bool(result.get('maintenancePending'))
            if pending and result.get('requiresConfirmation'):
                if result.get('operationId'):
                    error = IPCError(result['message'] + '；本次操作未发送。')
                    error.details = {'reason': 'cliMaintenancePending', 'operationId': result['operationId'],
                                     'threadId': result['threadId']}
                    raise error
                raise ValueError(result['message'])
            if follow_account and not pending:
                self._verify_cli_file_auth(thread_id)
        except DaemonEnvironmentUnavailable as error:
            # Native identity could not be established. Keep the original
            # runtime; native admission still protects every following request.
            if pending or self._cli_recovery_record().get('phase') in pending_phases:
                raise IPCError('CLI 아직 서비스 복구 결과가 확인되지 않았으니 먼저 확인해주세요 CLI 회로망; 작업이 전송되지 않았습니다。') from error
            if known_drift:
                raise IPCError('CLI 액세스가 변경되었지만 기본 서비스를 확인할 수 없습니다. 작업이 전송되지 않았습니다。') from error
            return
        except (ValueError, OSError, AppServerError) as error:
            if pending or self._cli_recovery_record().get('phase') in pending_phases:
                raise IPCError('CLI 连接恢复暂受阻：' + str(error) + '；原任务和未确认操作保持不变。') from error
            if known_drift:
                raise IPCError('CLI 액세스 권한이 변경되었으며 확인되지 않았습니다. 작업이 전송되지 않았습니다.。') from error
            # A changed credential file or an unreachable inherited proxy does
            # not prove this thread needs it (NO_PROXY, local providers, pooled
            # connections and native token refresh can still work).

    def _verify_cli_file_auth(self, thread_id):
        from contextlib import closing
        from bridge.clients.codex.app_server import CodexAppServer
        from bridge.clients.codex.cli_session import CliSessions, _managed_cli
        from bridge.clients.codex.daemon_network import verify_file_auth
        from bridge.platforms.codex_daemon_env import read_daemon_environment
        cli = self.cli_sessions
        if not isinstance(cli, CliSessions) or cli.alias is not None:
            return
        with cli.lock:
            binding = ((cli.metadata.get(thread_id) or {}).get('fileAuthGeneration')
                       if cli.client.process is not None and cli.joined.get(thread_id) is cli.client.process else None)
        if not binding:
            return
        executable = _managed_cli(cli.home)
        if executable is None or not Path(cli.client.socket_path).exists():
            return
        try:
            generation = read_daemon_environment(cli.home, executable, ())[1]
            if hashlib.sha256(json.dumps(generation).encode()).hexdigest() != binding:
                return
            with closing(CodexAppServer(cli.client.socket_path, cli=executable,
                                        client_name='codex-mobile-bridge-auth-check')) as probe:
                if Path(probe.connect()['codexHome']).resolve() != cli.home.resolve():
                    return
                thread = probe.request('thread/read', {'threadId': thread_id, 'includeTurns': False}, replay_safe=True)['thread']
                if thread.get('id') != thread_id or not thread.get('modelProvider'):
                    return
                config = probe.request('config/read', {'includeLayers': False}, replay_safe=True)['config']
                mismatch = None
                try:
                    verify_file_auth(probe, cli.home, config, thread['modelProvider'], known_factory=True)
                except IPCError as error:
                    mismatch = error
            if mismatch and read_daemon_environment(cli.home, executable, ())[1] == generation:
                raise mismatch
        except (AppServerError, OSError, ValueError):
            # Inspection failure cannot prove the cached credential is wrong.
            return

    def _cli_recovery_record(self):
        path = self.data_dir / 'cli-daemon-recovery.json'
        # Windows readers do not share deletion; cancellation replaces this
        # record under the same lock after the short read has closed its handle.
        with self.cli_maintenance.lock:
            return json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}

    def _activate_cli_recovery(self, thread_id, plan):
        from bridge.clients.codex.cli_session import _managed_cli
        from bridge.clients.codex.daemon_network import configuration_stamp
        from bridge.platforms.codex_daemon_env import read_daemon_environment
        cli = self.cli_sessions
        record = self._cli_recovery_record()
        if (record.get('phase') != 'complete' or record.get('providerPhase') != 'authorized'
                or record.get('providerTarget') != plan or plan['before']['id'] != thread_id
                or configuration_stamp(cli.home) != record['configuration']):
            raise IPCError('확인된 대상 액세스 또는 세션이 변경되었습니다. 다시 확인하세요. 세션이 마이그레이션되지 않았습니다。')
        generation = read_daemon_environment(cli.home, _managed_cli(cli.home), ())[1]
        if hashlib.sha256(json.dumps(generation).encode()).hexdigest() != record.get('resumedGeneration'):
            raise IPCError('기본 서비스가 변경되었습니다. 다시 확인하고 확인해 주세요. 세션이 마이그레이션되지 않았습니다。')
        dispatched = False
        def before_resume():
            nonlocal dispatched
            current = read_daemon_environment(cli.home, _managed_cli(cli.home), ())[1]
            if (hashlib.sha256(json.dumps(current).encode()).hexdigest() != record.get('resumedGeneration')
                    or configuration_stamp(cli.home) != record['configuration']):
                raise IPCError('기본 서비스 또는 확정된 목적지가 변경된 경우 세션이 마이그레이션되지 않았습니다.。')
            record['phase'] = 'resuming'
            record['resumeWasCold'] = True  # CliSessions checked notLoaded before invoking this callback.
            private_json(self.data_dir / 'cli-daemon-recovery.json', record)
            dispatched = True
        try:
            session = self.live.get(thread_id)
            with cli.lock:
                joined = cli.joined.get(thread_id) is not None and cli.joined.get(thread_id) is cli.client.process
            if session and session.runtime == 'cli' and not joined:
                with session.condition:
                    session.connected = False
                    session.changed()
            session = self.activate(thread_id, _cli_recovery=(plan, before_resume))
            if not dispatched or session.runtime != 'cli':
                raise IPCError('已确认的原生接续尚未执行，请重新核对连接；未确认目标接入生效。')
        except Exception as error:
            native = error
            while getattr(native, '__cause__', None) is not None:
                native = native.__cause__
            if dispatched and getattr(native, 'rpc_error', None) is not None:
                record.update(phase='complete', providerPhase='failed')
                private_json(self.data_dir / 'cli-daemon-recovery.json', record)
            raise
        record.update(phase='complete', providerPhase='complete')
        private_json(self.data_dir / 'cli-daemon-recovery.json', record)
        if plan.get('kind') == 'api':
            with cli.lock:
                metadata = cli.metadata.get(thread_id)
                if (metadata and metadata.get('modelProvider') == plan['provider'] and not metadata.get('cleanupOnly')
                        and cli.client.process is not None and cli.joined.get(thread_id) is cli.client.process):
                    metadata['fileAuthGeneration'] = record['resumedGeneration']
        return session

    def _verify_cli_target(self, probe, config, plan, cli, executable):
        from bridge.features.accounts.cli_sync import LocalCliSync
        from bridge.clients.codex.daemon_network import native_recovery_target, AUTH_ENV_NAMES
        from bridge.platforms.codex_daemon_env import read_daemon_environment
        snapshot = probe.request('config/read', {'includeLayers': True, 'cwd': plan['before']['cwd']}, replay_safe=True)
        config = snapshot['config']
        sync = LocalCliSync(self)
        target = sync.recovery_target(config)
        if target is None:
            names = set(AUTH_ENV_NAMES) | cli._required_model_environment(config, plan['provider'])
            environment, _ = read_daemon_environment(cli.home, executable, names)
            target = native_recovery_target(cli.home, config, plan['before']['modelProvider'], environment, snapshot.get('layers') or [])
        if target['identity'] != plan['identity'] or plan['provider'] not in target['aliases']:
            raise ValueError('대상 액세스가 변경되었으며 세션이 마이그레이션되지 않았습니다. 다시 확인하고 확인해 주세요')
        if target.get('accountId'):
            sync.verify_runtime_auth(probe, target)
        elif sync.current_file_auth_matches(probe, target) is False:
            raise ValueError('새 서비스는 아직 확인된 기본 인증을 사용하지 않았으며 세션이 계속되지 않았습니다.')

    @staticmethod
    def _check_windows_cli_drain(cli, executable, generation):
        if sys.platform == 'win32':
            from bridge.platforms.codex_daemon_env import read_daemon_environment
            from bridge.platforms.windows.codex_daemon_env import SHUTDOWN_FLAG
            values, current = read_daemon_environment(cli.home, executable, {SHUTDOWN_FLAG})
            if current != generation or values.get(SHUTDOWN_FLAG) != '1':
                raise IPCError('현재 CLI 정상적인 배수 기능이나 프로세스 ID가 확인되지 않았습니다. 원래 클라이언트에서 처리해 주세요.。')

    def _drain_cli_daemon(self, cli, executable, generation, configuration, updates, preserved, connections=(), *,
                          follow_system_proxy=False, provider_plan=None, release_operation=None,
                          waiting_operation=None, setting_verified=False, auto_proxy=None):
        from contextlib import closing, nullcontext
        from bridge.clients.codex.app_server import CodexAppServer, daemon_shutting_down
        from bridge.clients.codex.daemon_lifecycle import request_windows_shutdown
        from bridge.clients.codex.daemon_network import (configuration_stamp, graceful_restart_supported,
            current_proxy_replacement, proxy_update_stamp, reachable)
        from bridge.clients.codex.release import ReleaseNotSent
        from bridge.features.accounts.cli_sync import LocalCliSync
        from bridge.platforms.codex_daemon_env import stop_daemon_gracefully
        key = hashlib.sha256(json.dumps(generation).encode()).hexdigest()
        previous = self._cli_recovery_record()
        if previous.get('phase') == 'waiting' and release_operation and previous.get('operationId') != waiting_operation:
            raise ReleaseNotSent('이 구성에는 이미 보류 중인 구성이 있습니다. CLI 복원하세요. 먼저 복원을 취소하고 기다려 주세요.')
        own_setting = (waiting_operation is not None and setting_verified
                       and previous.get('operationId') == waiting_operation and previous.get('phase') == 'configuringUnknown')
        if previous.get('phase') == 'resuming' or (not own_setting and previous.get('generation') == key
                and previous.get('phase') in ('configuringUnknown', 'draining', 'starting')):
            raise ValueError('原 CLI 正在排空或退出结果待核对，不会重复发送退出信号')
        drain = nullcontext()
        if sys.platform == 'win32':
            from bridge.platforms.windows.codex_daemon_env import windows_daemon_drain
            drain = windows_daemon_drain(cli.home, executable, generation)
        with drain as windows:
            known_shutdown = (windows is not None and cli.configuration_generation == key
                              and cli.client.is_shutting_down)
            observe = windows is not None and (windows.observe_only or known_shutdown)
            if not observe:
                with closing(CodexAppServer(cli.client.socket_path, cli=executable,
                                            client_name='codex-mobile-bridge-final-idle-check')) as probe:
                    try:
                        if not graceful_restart_supported(probe.connect()):
                            raise ValueError('현재 CLI 해당 버전은 안전한 비우기 기능이 아직 검증되지 않았습니다. 컴퓨터를 정상적으로 다시 시작하십시오.')
                        LocalCliSync.check_idle_daemon(probe, cli.home)
                        if waiting_operation is not None:
                            self._verify_cli_recovery_thread(probe, cli, previous['targetThread'])
                    except Exception as error:
                        if windows is None or not (getattr(probe, 'is_shutting_down', False)
                                or daemon_shutting_down(getattr(error, 'rpc_error', None))):
                            raise ReleaseNotSent(error) from error
                        observe = True
            receipt = maintenance_receipt(previous) if waiting_operation is not None else {}
            if previous.get('scopeRequestId') == waiting_operation and waiting_operation is not None:
                receipt.update({name: previous[name] for name in (
                    'scopeRequestId', 'scopeKey', 'scopeBinding', 'scopeBefore', 'scopeProcessGeneration', 'scopeImpact')})
            record = {**receipt, 'generation': key, 'phase': 'draining', 'configuration': configuration,
                      'connections': sorted(set(connections) |
                          {row['connectionToken'] for row in cli.metadata.values() if row.get('connectionToken')} |
                          {token for token, process in cli.release_receipts.items() if process is cli.client.process})}
            if follow_system_proxy:
                record['followSystemProxy'] = True
            if auto_proxy:
                scheme = auto_proxy['scheme']
                record['automaticProxy'] = {'scheme': scheme, 'stamp': proxy_update_stamp(updates, scheme)}
            if provider_plan:
                record['providerTarget'] = provider_plan
                record['providerPhase'] = 'authorized'
            if release_operation:
                operation_id, identity, release_key = release_operation
                record.update(purpose='release', operationId=operation_id, releasedThread=identity, releaseKey=release_key)
            def checkpoint():
                if (auto_proxy and not observe and
                        (current_proxy_replacement(auto_proxy) != updates or reachable(auto_proxy['previous']))):
                    raise ReleaseNotSent('当前系统代理已变化，请重新继续会话；未退出服务')
                if configuration_stamp(cli.home) != configuration or self.closed.is_set() or not self.observation_enabled():
                    raise ReleaseNotSent('구성이 변경 중이거나 액세스가 닫혀 서비스가 종료되지 않았습니다.')
                with self.cli_maintenance.lock:
                    self._verify_cli_waiting_dispatch(waiting_operation, setting_verified=own_setting)
                    if record.get('scopeRequestId'):
                        self.cli_scope.check_cancelled(record['scopeRequestId'])
                    cli.recovery_environment = {'generation': key, 'updates': updates, 'preserved': preserved}
                    if auto_proxy:
                        cli.recovery_environment['autoProxySpec'] = auto_proxy
                    private_json(self.data_dir / 'cli-daemon-recovery.json', record)
                    if record.get('scopeRequestId'):
                        self.cli_scope.dispatched.add(record['scopeRequestId'])
            if windows is None:
                checkpoint()
                stop_daemon_gracefully(cli.home, executable, generation, graceful_only=True)
            else:
                if observe:
                    if not windows.observe_only:
                        windows.remember_shutdown()
                    checkpoint()
                else:
                    request_windows_shutdown(windows, checkpoint)
                windows.wait(10)
        cli.close()
        if cli.daemon_status() != 'stopped':
            raise ValueError('原 CLI 退出仍待核对，不会重复发送退出信号')
        cli.drained_connections.update(record['connections'])
        record['phase'] = 'released' if record.get('purpose') == 'release' else 'stopped'
        private_json(self.data_dir / 'cli-daemon-recovery.json', record)

    def _resume_cli_recovery(self, cli, executable, record, *, check_only=False):
        from contextlib import closing
        from bridge.clients.codex.app_server import CodexAppServer
        from bridge.clients.codex.cli_session import _managed_cli
        from bridge.clients.codex.daemon_network import (configuration_stamp, current_proxy_replacement,
            file_auth_provider, proxy_update_stamp)
        from bridge.platforms.codex_daemon_env import read_daemon_environment
        def current_generation():
            auto_proxy = record.get('automaticProxy')
            if not auto_proxy:
                return read_daemon_environment(cli.home, executable, ())[1]
            scheme = auto_proxy.get('scheme')
            if scheme not in ('http', 'https'):
                raise ValueError('현재 에이전트 복구 영수증을 확인할 수 없습니다. 세션이 계속되지 않습니다')
            key = scheme + '_proxy'
            values, generation = read_daemon_environment(cli.home, executable, (key, key.upper()))
            if proxy_update_stamp(values, scheme) != auto_proxy.get('stamp'):
                raise ValueError('当前 CLI 代理环境与已核验的恢复目标不符；不会再次退出服务')
            if configuration_stamp(cli.home) != record['configuration']:
                raise ValueError('새로운 에이전트를 인증할 때 CLI 구성이 변경되었습니다. 세션이 계속되지 않음')
            return generation

        def verify_proxy_setting():
            released_auth = record.get('releasedAuth')
            if record.get('followSystemProxy') or record.get('providerTarget') or released_auth:
                with closing(CodexAppServer(cli.client.socket_path, cli=executable,
                                            client_name='codex-mobile-bridge-network-verify')) as probe:
                    info = probe.connect()
                    if Path(info['codexHome']).resolve() != cli.home.resolve():
                        raise ValueError('CLI 서비스가 이 구성에 속하지 않습니다. 복구 결과를 확인해야 합니다.')
                    params = {'includeLayers': False}
                    if released_auth:
                        params['cwd'] = released_auth['cwd']
                    config = probe.request('config/read', params, replay_safe=True)['config']
                    if record.get('followSystemProxy') and (config.get('features') or {}).get('respect_system_proxy') is not True:
                        raise ValueError('新 CLI 服务尚未启用系统代理跟随，请核对配置；不会再次退出服务')
                    plan = record.get('providerTarget')
                    if plan:
                        self._verify_cli_target(probe, config, plan, cli, executable)
                    if released_auth:
                        from bridge.features.accounts.cli_sync import LocalCliSync
                        provider = released_auth['provider']
                        if ((config.get('model_provider') or 'openai') != provider or not file_auth_provider(config, provider)
                                or LocalCliSync(self).current_file_auth_matches(probe, released_auth) is not True
                                or configuration_stamp(cli.home) != record['configuration']):
                            raise ValueError('출시된 네이티브 서비스는 현재 인증을 확인하지 않았습니다. 세션이 계속되지 않았습니다.')
        status = maintenance_daemon_status(cli, record)
        if status == 'running':
            generation = read_daemon_environment(cli.home, executable, ())[1]
            if hashlib.sha256(json.dumps(generation).encode()).hexdigest() == record['generation']:
                raise ValueError('原 CLI 仍在排空任务，请等待完成；不会重复发送退出信号')
            if record.get('automaticProxy') and current_generation() != generation:
                raise ValueError('검증기간 CLI 프로세스가 변경되었습니다. 서비스를 다시 종료하지 않습니다')
            verify_proxy_setting()
            record['resumedGeneration'] = hashlib.sha256(json.dumps(generation).encode()).hexdigest()
            if record.get('releasedAuth') or record.get('providerTarget'):
                cli.configuration_stamp = record['configuration']
                cli.configuration_generation = record['resumedGeneration']
            record['phase'] = 'complete'
            private_json(self.data_dir / 'cli-daemon-recovery.json', record)
            return False
        if check_only:
            return False
        if status != 'stopped' or record['phase'] == 'starting':
            raise ValueError('CLI 服务启停结果待核对，请在电脑端检查；不会重放操作')
        environment = cli.recovery_environment
        if not environment or environment['generation'] != record['generation']:
            raise ValueError('이전 서비스 환경을 재확인할 수 없습니다. 컴퓨터에서 이 구성을 정상적으로 시작한 후 계속하십시오.')
        updates = environment['updates']
        if record.get('automaticProxy'):
            spec = environment.get('autoProxySpec')
            updates = current_proxy_replacement(spec) if spec else {}
            if not updates:
                raise ValueError('이 구성의 시스템 에이전트를 일시적으로 사용할 수 없습니다. 복구 가능하신 후 재확인 부탁드리며, 다른 에이전트는 대여되지 않습니다.')
            scheme = spec['scheme']
            record['automaticProxy'] = {'scheme': scheme, 'stamp': proxy_update_stamp(updates, scheme)}
        if configuration_stamp(cli.home) != record['configuration']:
            raise ValueError('종료 중에 인증 또는 구성이 변경되었습니다. 계속하려면 컴퓨터에서 이 구성을 정상적으로 활성화하십시오.')
        cli.drained_connections.update(record['connections'])
        record['phase'] = 'starting'
        private_json(self.data_dir / 'cli-daemon-recovery.json', record)
        cli._start_daemon(updates, environment['preserved'])
        cli.daemon_start_generation += 1
        executable = _managed_cli(cli.home) or executable
        verify_proxy_setting()
        record['resumedGeneration'] = hashlib.sha256(json.dumps(current_generation()).encode()).hexdigest()
        cli.configuration_stamp = record['configuration']
        cli.configuration_generation = record['resumedGeneration']
        record['phase'] = 'complete'
        private_json(self.data_dir / 'cli-daemon-recovery.json', record)
        return True

    def _cli_state(self, thread_id, state):
        if not isinstance(state, dict) or state.get('id') != thread_id:
            return
        with self.lock:
            session = self.live.get(thread_id)
        if session is None or session.origin not in ('cli', 'ide') or self.closed.is_set():
            return
        with session.condition:
            if (session.origin == 'ide' and session.desktop_owner_probe == 'found' or
                    not session.native_attaching and not (session.runtime == 'cli' and session.connected)):
                return
            newly_connected = not session.connected or session.runtime != 'cli'
            session.state = state
            if state.get('modelProvider'):
                session.saved_provider = state['modelProvider']
            session.runtime = 'cli'
            session.owner = 'cli:' + thread_id
            session.connected = True
            session.discovering = False
            session.error = None
            if newly_connected:
                session.cli_recovery = None
            session.access = self._access(session.origin, session)
            session.changed()
        if newly_connected:
            logging.getLogger(__name__).info("Codex connection transition thread=%s cause=native_attached", thread_id)
        with self.lock:
            self.notification_dirty.add(thread_id)
        self.notification_event.set()

    def _cli_disconnected(self, thread_id=None):
        if not self.closed.is_set():
            logging.getLogger(__name__).info("Codex connection transition thread=%s cause=%s",
                                            thread_id or 'all', 'native_thread_revoked' if thread_id else 'native_proxy_disconnected')
        with self.lock:
            sessions = list(self.live.values())
        for session in sessions:
            if thread_id is None or session.id == thread_id:
                with session.condition:
                    session.native_goal_supported = None
                self._invalidate(session, 'CLI 连接已断开，请重新连接；未自动重发任何操作。', runtime='cli')
        with self.lock:
            observers = list(self.cli_notifications.values())
            self.notification_cursor = 0
            self.notification_boundary.clear()
        for observer in observers:
            if thread_id is None or observer.id == thread_id:
                self.release_notification_session(observer)
        self.notification_event.set()

    def cli_connections(self):
        rows = []
        with self.lock:
            followers = [session for session in self.live.values() if session.origin == 'ide'
                         and session.connected and session.runtime == 'desktop' and session.owner]
        for session in followers:
            owner, generation = session.owner, self.ipc.client_id
            callback = lambda stop, sid=session.id, owner=owner, generation=generation: self._release_ide_follower(sid, owner, generation, stop)
            release = lambda stop, callback=callback, sid=session.id: self._release_cli_connection(sid, callback, stop)
            rows.append({'key': ':'.join([self.host, session.id, owner, generation]), 'sessionId': session.id,
                         'provider': 'codex', 'title': session.view().get('title') or session.id,
                         'host': self.host, 'location': self.host_label + ' · VS Code', '_release': release})
        for row in self.cli_sessions.cli_connections():
            callback, sid = row['_release'], row['sessionId']
            release = lambda stop, callback=callback, sid=sid: self._release_cli_connection(sid, callback, stop)
            callbacks = {}
            callbacks.update(self.cli_force_callbacks({**row, 'host': self.host}))
            if '_check' in row:
                callbacks['_check'] = lambda callback=row['_check'], sid=sid, key=row['key']: self._check_cli_connection(
                    sid, callback, key=key)
                from bridge.clients.codex.daemon_network import graceful_restart_supported
                if (self.cli_sessions.alias is None and sys.platform in ('darwin', 'linux', 'win32') and
                        graceful_restart_supported(getattr(self.cli_sessions.client, 'server_info', None) or {})):
                    callbacks['canUnload'] = True
                    callbacks['_unload'] = lambda operation_id, callback=row['_check'], sid=sid, key=row['key']: self._unload_cli_connection(sid, key, callback, operation_id)
            rows.append({**row, 'host': self.host, '_release': release, **callbacks})
        if self.host == 'local':
            with self.lock:
                sources = list(self.remote_bridges.values())
            if self.entries is not None:
                with self.entries.lock:
                    sources += list(self.entries.bridges.values())
            for source in sources:
                rows.extend(source.cli_connections())
        return rows

    def cli_force_callbacks(self, row):
        if row.get('provider') != 'codex':
            return {}
        host = row.get('host')
        if host != self.host:
            if self.host == 'local':
                with self.lock:
                    remote = self.remote_bridges.get(host)
                if remote is not None:
                    return remote.cli_force_callbacks(row)
            if self.host == 'local' and isinstance(host, str) and host.startswith(('codex:', 'wsl:')) and self.entries is not None:
                with self.entries.lock:
                    entry = self.entries.bridges.get(host)
                if entry is None and host.startswith('wsl:'):
                    try:
                        entry = self.entries.get(host)
                    except (ValueError, KeyError, OSError):
                        return {}
                if entry is not None:
                    return entry.cli_force_callbacks(row)
            return {}
        sid, key = row.get('sessionId'), row.get('key')
        if self.cli_scope.target is not None and isinstance(sid, str) and isinstance(key, str):
            with self.lock:
                origin = self.origins.get(sid) or getattr(self.live.get(sid), 'origin', None)
            if origin is not None and origin != 'cli':
                return {}
            return {**self.cli_scope.descriptor(), 'canForce': True,
                    '_force_preview': lambda: self.cli_scope.preview(sid, key),
                    '_force': lambda op, binding: self._release_cli_scope(sid, key, op, binding, force=True),
                    '_scope_preview': lambda: self.cli_scope.preview(sid, key),
                    '_scope_release': lambda op, binding: self._release_cli_scope(sid, key, op, binding),
                    '_scope_force': lambda op, binding: self._release_cli_scope(sid, key, op, binding, force=True),
                    '_scope_cancel': self.cli_scope.cancel,
                    '_check': lambda: self._check_cli_connection(sid, None, key=key)}
        if not isinstance(sid, str) or not isinstance(key, str) or not self.cli_force.available():
            return {}
        try:
            if self.store.get(sid).get('origin') != 'cli':
                return {}
        except (KeyError, OSError, StoreUnavailable):
            return {}
        return {**self.cli_scope.descriptor(), 'canForce': True,
                '_force_preview': lambda: self.cli_force.preview(sid, connection=key),
                '_force': lambda operation_id, generation: self._force_cli_connection(sid, key, operation_id, generation),
                '_scope_preview': lambda: self.cli_scope.preview(sid, key),
                '_scope_release': lambda operation_id, generation: self._release_cli_scope(sid, key, operation_id, generation),
                '_scope_force': lambda operation_id, generation: self._release_cli_scope(sid, key, operation_id, generation, force=True),
                '_scope_cancel': self.cli_scope.cancel,
                '_check': lambda: self._check_cli_connection(sid, None, key=key)}

    @operation
    def _release_cli_scope(self, sid, key, operation_id, generation, *, force=False):
        return (self.cli_scope.force if force else self.cli_scope.release)(sid, key, operation_id, generation)

    def _target_cli_membership(self, home=None, *, refresh=False):
        """Resolve old receipts in the verified target home, never infer from an absent cache."""
        with self.submit_lock:
            entries = {key: dict(row) for key, row in self.submissions.items()
                       if row.get('status') in ('queued', 'unknown')}
        if home is None:
            cached = self.cli_scope.target.control.cached() if self.cli_scope.target else None
            home = (cached or {}).get('generation', {}).get('home')
        stamp = (home, [(key, row['status'], row.get('runtime'), row.get('origin'), row.get('cliHome'), row.get('cliHomeVerified'))
                        for key, row in entries.items()])
        previous = getattr(self, '_cli_scope_membership', None)
        if not refresh and previous and previous[0] == stamp:
            return previous[1]
        members, saved = {}, {}
        for key, row in entries.items():
            kind, sid = 'unknown', key.split(':', 1)[0]
            if row.get('runtime') == 'cli' and row.get('cliHome') and home:
                kind = 'cli' if row['cliHome'] == home else 'other' if row.get('cliHomeVerified') else 'unknown'
            elif row.get('runtime') == 'desktop' and row.get('origin') in ('desktop', 'ide'):
                kind = 'other'
            elif home and self.cli_scope.target:
                if sid not in saved:
                    try:
                        saved[sid] = self.cli_scope.target.saved(sid, home).get('origin')
                    except (ValueError, KeyError, OSError, RuntimeError, StoreUnavailable):
                        saved[sid] = None
                kind = 'cli' if saved[sid] == 'cli' else 'other' if saved[sid] == 'desktop' else 'unknown'
            members[key] = kind
        self._cli_scope_membership = stamp, members
        return members

    def _target_cli_impact(self, home=None):
        rows = [{'sessionId': row['sessionId'], 'connectionKey': row['key']}
                for row in self.cli_sessions.cli_connections()]
        known = {row['sessionId'] for row in rows}
        for key, kind in self._target_cli_membership(home, refresh=True).items():
            sid = key.split(':', 1)[0]
            if kind == 'cli' and sid not in known:
                rows.append({'sessionId': sid, 'connectionKey': None})
                known.add(sid)
        return rows

    def _target_cli_pending(self, home=None):
        members = self._target_cli_membership(home)
        with self.cli_sessions.lock:
            return bool(self.cli_sessions.attaching or any(self.cli_sessions.requests.values())
                        or any(kind != 'other' for kind in members.values()))

    def _target_cli_cancel_queued(self, home=None, operation_id=None, scope_key=None):
        members = self._target_cli_membership(home)
        with self.submit_lock:
            rows = [key for key, row in self.submissions.items()
                    if row.get('status') == 'queued' and members.get(key) == 'cli']
            unresolved = [key for key, row in self.submissions.items()
                          if row.get('status') == 'queued' and members.get(key, 'unknown') == 'unknown']
            for key in rows:
                self.submissions[key]['status'] = 'cancelled'
            for key in unresolved:
                self.submissions[key]['cliRelease'] = {'requestId': operation_id, 'home': home, 'scopeKey': scope_key}
            if rows or unresolved:
                self._save_ledger()
        return {'cancelledQueued': len(rows), 'unresolvedQueued': unresolved}

    def _settle_scope_queued(self, session, key):
        with self.submit_lock:
            marker = (self.submissions.get(key) or {}).get('cliRelease')
        if not marker:
            return False
        kind = self._target_cli_membership(marker['home'], refresh=True).get(key, 'unknown')
        with self.submit_lock:
            row = self.submissions.get(key)
            if not row or row.get('status') != 'queued':
                return True
            if kind == 'cli':
                row['status'] = 'cancelled'
            elif kind == 'other':
                row.pop('cliRelease', None)
            else:
                return True
            self._save_ledger()
        with session.condition:
            session.changed()
        return kind != 'other'

    def _target_cli_released(self, result):
        tokens = {row['connectionKey'] for row in result['impact'] if row['connectionKey']}
        current = self.cli_sessions.cli_connections()
        if all(row['key'] in tokens for row in current):
            self.cli_sessions.close()
        self.cli_scope.record_local_released(result)

    @operation
    def _force_cli_connection(self, sid, key, operation_id, generation):
        result = self.cli_force.execute(sid, operation_id, generation, connection=key)
        if result['status'] == 'released':
            self.cli_scope.record_released(result)
        return result

    def _release_ide_follower(self, sid, owner, generation, stop):
        session = self.live[sid]
        if (not session.connected or session.runtime != 'desktop' or session.owner != owner
                or self.ipc.client_id != generation):
            raise ValueError('原 VS Code 连接已变化，未释放新的连接')
        if session.view().get('status') != 'idle':
            if stop:
                self.interrupt(sid)
            return {'status': 'waiting'}
        self.ipc.follow(sid, owner, False, host=self.native_host)
        return {'status': 'detached', 'notice': '게이트웨이 연결이 해제되었으며 원래 상태로 복원할 수 있습니다. VS Code 세션 계속。'}

    @operation
    def _release_cli_connection(self, sid, callback, stop):
        session = self.session(sid, attach=False)
        with session.activation_lock, session.action_lock, session.attach_lock:
            with self.submit_lock:
                entries = [value for key, value in self.submissions.items() if key.startswith(sid + ':')]
                if any(value.get('status') == 'unknown' for value in entries):
                    raise ValueError('아직 전송 결과가 확인되지 않았습니다. 먼저 확인하시기 바랍니다. 출시되지 않음 CLI 연결')
                queued = [value for value in entries if value.get('status') == 'queued']
                if queued and not stop:
                    return {'status': 'waiting'}
                if queued:
                    for value in queued:
                        value['status'] = 'cancelled'
                    self._save_ledger()
            result = callback(stop)
            self._record_cli_release(session, result)
            return result

    @operation
    def _unload_cli_connection(self, sid, key, check, operation_id=None):
        """Explicit maintenance confirmation; never called by reading or reconnecting."""
        from bridge.clients.codex.cli_session import _managed_cli
        from bridge.clients.codex.daemon_network import AUTH_ENV_NAMES, PROXY_NAMES, configuration_stamp
        from bridge.clients.codex.daemon_lifecycle import maintenance_lock
        from bridge.clients.codex.release import ReleaseNotSent
        from bridge.platforms.codex_daemon_env import read_daemon_environment
        session = self.session(sid, attach=False, background=True)
        cli = self.cli_sessions
        with (session.activation_lock, session.action_lock, session.attach_lock, self.accounts.gate, cli.start_lock,
              maintenance_lock(cli.home)):
            try:
                verified = check()
                if verified['status'] == 'released':
                    self._record_cli_release(session, verified)
                    return verified
                if (verified['status'] != 'detached' or cli.alias is not None or
                        sys.platform not in ('darwin', 'linux', 'win32') or cli.attaching or any(cli.requests.values()) or
                        any(row.get('cleanupOnly') for row in cli.metadata.values()) or
                        any(row.get('status') in ('queued', 'unknown') for row in self.submissions.values())):
                    raise ValueError('원주민 직업은 아직 안전하게 석방될 수 없습니다. 먼저 이 구성의 작업과 보류 중인 작업을 처리하세요.')
                executable = _managed_cli(cli.home)
                if executable is None:
                    raise ValueError('현재 확인 불가 CLI 제공하다')
                config = cli.client.request('config/read', {'includeLayers': False}, replay_safe=True)['config']
                before = cli.client.request('thread/read', {'threadId': sid, 'includeTurns': False}, replay_safe=True)['thread']
                identity = cli.persisted_identity(before)
                names = {*AUTH_ENV_NAMES, *PROXY_NAMES, 'CODEX_SQLITE_HOME', 'NO_PROXY', 'no_proxy'}
                for provider in (config.get('model_providers') or {}):
                    names.update(cli._required_model_environment(config, provider))
                original, generation = read_daemon_environment(cli.home, executable, names)
                self._check_windows_cli_drain(cli, executable, generation)
            except Exception as error:
                raise ReleaseNotSent(error) from error
            self._drain_cli_daemon(cli, executable, generation, configuration_stamp(cli.home), {},
                                   {name: original.get(name) for name in names}, connections=(key,),
                                   release_operation=(operation_id or str(uuid.uuid4()), identity, key))
            result = {'status': 'released', 'notice': '已正常退出此配置的共享 CLI 服务，原生占用已释放'}
            self._record_cli_release(session, result)
            return result

    @operation
    def _check_cli_connection(self, sid, callback, *, key=None):
        session = self.session(sid, attach=False, background=True)
        with session.activation_lock, session.action_lock, session.attach_lock:
            if key is not None and self.cli_scope.target is not None:
                with self.cli_scope.target.guard():
                    scoped = self.cli_scope.check(key)
                    if scoped is not None:
                        if scoped['status'] == 'released':
                            self.cli_scope.record_released(scoped)
                        return scoped
            if key is not None and self.cli_force.available():
                forced = self.cli_force.check_connection(sid, key)
                if forced is not None:
                    if forced['status'] == 'released':
                        self.cli_scope.record_released(forced)
                    return forced
                scoped = self.cli_scope.check(key)
                if scoped is not None:
                    if scoped['status'] == 'released':
                        self.cli_scope.record_released(scoped)
                    return scoped
            record = self._cli_recovery_record()
            if (record.get('phase') in ('draining', 'stopped') and isinstance(self.cli_sessions, CliSessions)
                    and self.cli_sessions.daemon_status() == 'stopped'):
                self.cli_sessions.drained_connections.update(record['connections'])
                record['phase'] = 'released' if record.get('purpose') == 'release' else 'stopped'
                private_json(self.data_dir / 'cli-daemon-recovery.json', record)
            if callback is None:
                return {'status': 'unknown', 'error': '원래 연결을 자동으로 확인할 수 없습니다. 원래 클라이언트에서 확인하세요.。'}
            result = callback()
            self._record_cli_release(session, result)
            return result

    def _record_cli_release(self, session, result):
        if result['status'] in ('released', 'detached'):
            self.released_cli.set(session.id, True)
            with self.lock:
                observer = self.cli_notifications.get(session.id)
            if observer is not None:
                self.release_notification_session(observer)
            with session.condition:
                session.connected = False
                session.error = result.get('notice', 'CLI 连接已释放，请点击继续会话重新连接')
                session.changed()

    def discovery_diagnostics(self, thread_id=None):
        if thread_id is not None:
            uuid.UUID(thread_id)
        sources = [(self, 'local')]
        if self.host == 'local':
            sources.extend((self.for_host(host), 'remote-' + str(index))
                           for index, host in enumerate(self.hosts.hosts(), 1))
        def inspect(source):
            bridge, label = source
            try:
                result = bridge.store.discovery_diagnostics(thread_id)
            except RemoteUnavailable:
                result = {'status': 'unavailable', 'phase': 'ssh', 'reason': 'remote_read_failed'}
            except (StoreUnavailable, OSError, ValueError):
                result = {'status': 'unavailable', 'phase': 'store', 'reason': 'store_read_failed'}
            return {'host': label, **result}
        with ThreadPoolExecutor(max_workers=min(4, len(sources))) as pool:
            reports = list(pool.map(inspect, sources))
        return {'schemaVersion': 1, 'generatedAt': int(time.time()),
                'remoteHostCount': len(sources) - 1, 'hosts': reports}

    def list(self, query="", limit=100, offset=0, archived=False, source='all', include_sources=False,
             local_only=False, host_label=None, entry=None, pin_order=False):
        if source not in ('all', 'desktop', 'cli', 'ide', 'wsl'):
            raise ValueError('지원되지 않는 세션 소스')
        if entry and entry not in ('desktop', 'all'):
            self.host_errors = []
            target = self.for_host(entry)
            try:
                return target.list(query=query, limit=limit, offset=offset, archived=archived,
                                   source=source, include_sources=include_sources, pin_order=pin_order)
            except (RemoteUnavailable, StoreUnavailable) as exc:
                self.host_errors = [{'host': entry, 'label': host_label or 'WSL', 'error': str(exc)}]
                return ([], []) if include_sources else []
        entry_errors = []
        sources = [(self, host_label or self.host_label)]
        if self.host == 'local' and not local_only:
            entries = self.entries.hosts() if self.entries is not None and entry != 'desktop' else {}
            for host, info in codex_list_hosts(self.hosts.hosts(), entries).items():
                label = info.get('displayName') or info.get('label') or info.get('alias') or host
                try:
                    sources.append((self.for_host(host), label))
                except (OSError, ValueError, KeyError) as exc:
                    entry_errors.append({'host': host, 'label': label, 'error': str(exc)})
        def read(host_source):
            bridge, label = host_source
            try:
                if bridge.host.startswith('wsl:'):
                    # WSL is a display category; its native source remains CLI.
                    wsl_source = 'wsl' if source in ('all', 'wsl') else 'desktop'
                    value = bridge.list(query=query, limit=limit + offset, archived=archived,
                                        source=wsl_source, include_sources=include_sources, pin_order=pin_order)
                    rows, available = value if include_sources else (value, [])
                    return rows, None, available
                # A host-scoped HTTP read can wait for that host. Aggregated
                # readers must never make local results wait for SSH.
                remote = self.host == 'local' and isinstance(bridge.store, RemoteStore)
                available = ((bridge.store.poll('available_sources', {}) if remote else
                              bridge.store.available_sources()) if include_sources else [])
                excluded = () if bridge.host.startswith('codex:') else ('ide',)
                available = [item for item in available if item not in excluded]
                pins = set(bridge.session_pins.identifiers())
                options = dict(limit=limit + offset, archived=archived, query=query, source=source,
                               **({'exclude_sources': excluded} if excluded else {}),
                               **({"pinned_ids": sorted(pins)} if pin_order else {}))
                if bridge.host == 'local' or bridge.host.startswith('codex:'):
                    options['project_roots'] = True
                elif isinstance(bridge.store, RemoteStore):
                    options['project_scope'] = True
                rows = ([] if source == 'wsl' else bridge.store.poll('list', options) if remote else
                        bridge.store.list(**options))
                rows = self.hosts.decorate(rows, bridge.host, label, bridge.organization_commands.native_memberships())
                live_titles = []
                with bridge.lock:
                    bridge.listed.update(row['id'] for row in rows)
                    for row in rows:
                        session = bridge.live.get(row['id'])
                        bridge.origins[row['id']] = row.get('origin', 'desktop')
                        row['bridgePinned'] = row['id'] in pins
                        row['connected'] = bool(session and session.connected)
                        row['access'] = bridge._access(row.get('origin', 'desktop'), session)
                        row.update(chat_title_fields(row.get('name') or row.get('title'), '未命名聊天'))
                        if session is not None:
                            live_titles.append((session, row))
                for session, row in live_titles:
                    session.observe_saved_title(row)
                return rows, None, available
            except (RemoteUnavailable, StoreUnavailable) as exc:
                return [], {'host': bridge.host, 'label': label, 'error': str(exc)}, []
        with ThreadPoolExecutor(max_workers=min(4, len(sources))) as pool:
            results = list(pool.map(read, sources))
        self.host_errors = entry_errors + [error for _, error, _ in results if error]
        rows = [row for group, _, _ in results for row in group]
        available_sources = {source for _, _, available in results for source in available}
        rows.sort(key=lambda row: (bool(pin_order and row.get('bridgePinned')), row['recency'], row['id'], row['host']), reverse=True)
        page = rows[offset:offset + limit]
        return (page, sorted(available_sources)) if include_sources else page

    def activity(self, identifiers):
        if not isinstance(identifiers, list) or len(identifiers) > 500 or any(not isinstance(v, str) for v in identifiers):
            raise ValueError("잘못된 채팅 상태 요청")
        with self.lock:
            sessions = []
            for identifier in dict.fromkeys(identifiers):
                if identifier not in self.listed:
                    continue
                session = self.live.get(identifier)
                if session is None:
                    session = self.live[identifier] = LiveSession(identifier, question_skips=self.question_skips)
                    session.activity_only = True
                    session.origin = self.origins.get(identifier, "desktop")
                    session.access = self._access(session.origin, session)
                session.sidebar_touched = time.monotonic()
                sessions.append(session)
            pending = [s for s in sessions if not s.connected and time.monotonic() >= s.retry_at]
            if pending and not self.activity_following:
                self.activity_following = True
                def follow():
                    try:
                        for session in pending:
                            if self.closed.is_set(): break
                            with session.condition:
                                now = time.monotonic()
                                session.retry_at = now + (.5 if now < session.desktop_recovery_until else 15)
                            self._attach(session, timeout=0)
                    finally:
                        with self.lock: self.activity_following = False
                threading.Thread(target=follow, daemon=True).start()
        try:
            identifiers = [s.id for s in sessions]
            recencies = (self.store.poll('recencies', {'identifiers': identifiers}) if isinstance(self.store, RemoteStore)
                         else self.store.recencies(identifiers))
        except (OSError, ValueError, StoreUnavailable, RemoteUnavailable):
            recencies = {}
        rows = []
        for session in sessions:
            with session.condition:
                state = session.state or {}
                turns = ordered_turns(state)
                last = next((t for t in reversed(turns) if t.get('turnId')), {})
                rows.append({'id': session.id, 'host': self.host, 'recency': recencies.get(session.id, 0), 'connected': session.connected,
                             'status': state.get('threadRuntimeStatus', {}).get('type') if session.connected else 'unknown',
                             'turnId': last.get('turnId'), 'turnStatus': last.get('status')})
        return rows

    def notification_candidates(self):
        sources = [self] if self.observation_enabled() else []
        if self.host == 'local' and sources:
            sources.extend(self.for_host(host, cached=True) for host in self.hosts.hosts(cached=True))
        rows = []
        for source in sources:
            if not source.observation_enabled():
                continue
            source.notification_event = self.notification_event
            try:
                # Metadata discovery also works when no App IPC is available.
                if not source.observation_enabled():
                    source.suspend_observation()
                    continue
                if source.notification_client_id != source.ipc.client_id:
                    source.notification_cursor = 0
                    source.notification_boundary.clear()
                    source.notification_client_id = source.ipc.client_id
                changes = (source.store.poll('notification_changes', {'since': source.notification_cursor})
                           if isinstance(source.store, RemoteStore) else
                           source.store.notification_changes(source.notification_cursor))
                cursor = max([source.notification_cursor] + [r['changed_at'] for r in changes])
                for row in changes:
                    if row['changed_at'] > source.notification_cursor or row['id'] not in source.notification_boundary:
                        rows.append({'id': row['id'], 'host': source.host})
                source.notification_boundary = {r['id'] for r in changes if r['changed_at'] == cursor}
                source.notification_cursor = cursor
            except (IPCError, RemoteUnavailable, StoreUnavailable):
                pass  # Preserve the cursor so the next discovery can recover.
        if self.host == 'local' and self.entries is not None:
            for identifier in self.entries.hosts():
                try:
                    rows.extend(self.entries.get(identifier).notification_candidates())
                except (IPCError, RemoteUnavailable, StoreUnavailable, KeyError, OSError, ValueError):
                    pass
        return rows

    def notification_updates(self):
        sources = [self] + list(self.remote_bridges.values()) if self.host == 'local' else [self]
        rows = []
        for source in sources:
            if not source.observation_enabled():
                continue
            with source.lock:
                identifiers = source.notification_dirty
                source.notification_dirty = set()
                sessions = [source.live[i] for i in identifiers if i in source.live]
            for session in sessions:
                with session.condition:
                    state = session.state or {}
                    if session.connected and (session.origin == 'cli' or session.watched or state.get('threadRuntimeStatus', {}).get('type') == 'active' or
                            any(t.get('status') == 'inProgress' for t in ordered_turns(state)) or pending_requests(state)):
                        rows.append({'id': session.id, 'host': source.host})
        if self.host == 'local' and self.entries is not None:
            # Existing instances only: a UI poll never registers or starts WSL.
            with self.entries.lock:
                entries = list(self.entries.bridges.values())
            for entry in entries:
                rows.extend(entry.notification_updates())
        return rows

    def release_notification_session(self, session):
        if session.runtime == 'cli-observer':
            with session.condition:
                session.watched = False
                session.connection_epoch += 1
                session.connected = False
                session.state = None
                session.retry_at = 0
                session.changed()
            return True
        # The scanner may already own the session condition. Yield to a
        # concurrent follow or queue mutation, then retry on the next scan.
        with ExitStack() as held:
            for lock in (session.attach_lock, session.action_lock):
                if not lock.acquire(blocking=False):
                    return False
                held.callback(lock.release)
            with session.condition:
                if session.notification_connecting:
                    # A scheduled probe may still be waiting to take attach_lock.
                    return False
                if not self.submit_lock.acquire(blocking=False):
                    return False
                try:
                    queued = any(k.startswith(session.id + ':') and v['status'] == 'queued' for k, v in self.submissions.items())
                finally:
                    self.submit_lock.release()
                session.watched = False
                if (session.viewers or queued or not session.activity_only or session.runtime == 'cli'
                        or session.connecting or session.activating):
                    return True
                if session.connected or session.discovering:
                    try:
                        self.ipc.follow(session.id, session.owner, False, host=self.native_host)
                    except IPCError:
                        pass
                # A sidebar can keep this session alive after the passive follow
                # ends. Release the snapshot and ignore late broadcasts from its owner.
                session.state = None
                session.owner = None
                session.connected = False
                session.discovering = False
                session.revision = None
                session.changed()
            return True

    def notification_session(self, thread_id):
        # Follow only; never parse saved history or activate an unloaded owner.
        if not self.observation_enabled():
            raise IPCError('이 앱에 대한 모바일 액세스가 비활성화되었습니다.')
        with self.lock:
            current = self.live.get(thread_id)
            origin = current.origin if current and current.origin_verified else self.origins.get(thread_id)
        if origin == 'cli':
            return self._cli_notification_session(thread_id)
        with self.lock:
            session = self.live.get(thread_id)
            if session is None:
                session = self.live[thread_id] = LiveSession(thread_id, question_skips=self.question_skips)
                session.activity_only = True
        if not session.watched:
            session.notification_probe_until = time.monotonic() + 10
        session.watched = True
        with session.condition:
            if not session.connected and not session.notification_connecting and not self.closed.is_set() and time.monotonic() >= session.retry_at:
                if not self.notification_slots.acquire(blocking=False):
                    # Wait for a probe slot, not for an owner RPC on the scanner.
                    session.notification_probe_until = time.monotonic() + 10
                    return session
                session.notification_connecting = True
                now = time.monotonic()
                session.retry_at = now + (.5 if now < session.desktop_recovery_until else 15)
                session.notification_probe_until = time.monotonic() + 10
                def follow():
                    started = time.monotonic()
                    try:
                        self._attach(session, timeout=0)
                    except (OSError, ValueError, KeyError, IPCError, RemoteUnavailable, StoreUnavailable):
                        pass  # An unavailable passive probe must never activate a chat.
                    finally:
                        with session.condition:
                            session.notification_connecting = False
                            session.condition.notify_all()
                        self.notification_slots.release()
                        self.notification_event.set()
                        logging.debug('notification stage=probe source=%s work_ms=%.1f',
                                     'local' if self.host == 'local' else 'remote', (time.monotonic() - started) * 1000)
                threading.Thread(target=follow, daemon=True).start()
        return session

    def _cli_notification_session(self, thread_id):
        # Keep observer state out of live execution sessions: a read-only native
        # status must never grant write capabilities or satisfy activate().
        with self.lock:
            session = self.cli_notifications.setdefault(thread_id, LiveSession(thread_id))
        with session.condition:
            session.runtime, session.origin = 'cli-observer', 'cli'
            session.access = {'source': 'cli', 'runtime': None, 'readOnly': True,
                              'canSend': False, 'canInterrupt': False, 'canApprove': False,
                              'canReconnect': False}
            if self.closed.is_set() or not self.observation_enabled() or self.released_cli.contains(thread_id):
                session.connected = False
                session.state = None
                return session
            if not session.watched:
                session.notification_probe_until = time.monotonic() + 10
            session.watched = True
            if session.notification_connecting or time.monotonic() < session.retry_at:
                return session
            if not self.notification_slots.acquire(blocking=False):
                session.notification_probe_until = time.monotonic() + 10
                return session
            session.notification_connecting = True
            session.notification_probe_until = time.monotonic() + 10
            epoch = session.connection_epoch
            session.retry_at = time.monotonic() + 5
            session.state, session.connected = None, False
        def observe():
            try:
                state = self.cli_sessions.observe(thread_id)
                with session.condition:
                    if (session.connection_epoch == epoch and session.watched and not self.closed.is_set()
                            and self.observation_enabled() and not self.released_cli.contains(thread_id)):
                        session.state = self.cli_notification_waits.project(thread_id, state) if state is not None else None
                        session.connected = state is not None
                        if state is None:
                            session.retry_at = time.monotonic() + 15
                        session.changed()
                    elif session.connection_epoch == epoch:
                        session.state, session.connected = None, False
                        session.changed()
            except (AppServerError, RemoteUnavailable, OSError, ValueError, KeyError):
                with session.condition:
                    if session.connection_epoch == epoch:
                        session.state, session.connected = None, False
                        session.retry_at = time.monotonic() + 15
                        session.changed()
            finally:
                with session.condition:
                    session.notification_connecting = False
                    session.condition.notify_all()
                self.notification_slots.release()
                self.notification_event.set()
        threading.Thread(target=observe, daemon=True, name='cli-notification-read').start()
        return session

    @operation(entry_only=True)
    def upload(self, thread_id, identifier, name, data):
        self.store.get(thread_id)  # Uploads do not activate a desktop chat.
        return self.uploads.put(thread_id, identifier, name, data)

    def _desktop_metadata_operation(self, cwd, operation, failure_message, *, require_shared=False):
        from bridge.clients.codex.desktop_runtime import connect, initialization_lock
        from bridge.clients.codex.app_server import AppServerError, AppServerRequestNotSent
        from bridge.features.sessions.create import _runtime_operation
        with ExitStack() as locks:
            try:
                if self.host == 'local' and sys.platform in SUPPORTED_PLATFORMS:
                    # Every gateway using this home must finish its metadata
                    # transaction before initialization may quit the original App.
                    locks.enter_context(initialization_lock(self.codex_home))
                client = connect(self.codex_home, self.catalog_reader.executable) if self.host == 'local' else None
            except (AppServerError, OSError, ValueError) as exc:
                # Only connection/identity checks have run; no metadata write was sent.
                raise CreationUnavailable(str(exc)) from exc
            if client is None:
                if require_shared and self.host == 'local' and sys.platform in SUPPORTED_PLATFORMS:
                    raise CreationUnavailable('原生侧聊连接正在等待准备；桌面任务结束并确认空闲后会自动完成。也可在账号管理中查看准备状态；尚未创建侧边聊天')
                return _runtime_operation(self.catalog_reader.executable, self.codex_home, cwd, operation,
                                          failure_message=failure_message, **_runtime_scope(self.host))
            attempted = False
            def request(*args, **kwargs):
                nonlocal attempted
                previous = attempted
                attempted = True
                try:
                    value = client.request(*args, **kwargs)
                except AppServerRequestNotSent as exc:
                    if not previous:
                        raise CreationUnavailable(str(exc)) from exc
                    raise
                return value
            try:
                return operation(request)
            except AppServerError as exc:
                # A shared-runtime operation is never retried through a new writer.
                raise CreationError(failure_message) from exc
            finally:
                client.close()  # Disconnect this Bridge only; the original App owns the runtime.

    def _invalidate_attached_threads(self, parent_id):
        if self.host != 'local' or not parent_id:
            return
        try:
            self.ipc.invalidate_attached_threads(parent_id)
        except (IPCError, OSError, ValueError):
            # A native UI refresh failure must not turn a completed mutation into
            # an unknown write or cause the durable operation to be submitted again.
            logging.debug('Codex attached thread cache invalidation unavailable')

    @operation
    def side_chat(self, thread_id, owner, action, body):
        self.store.get(thread_id)
        if action == 'list':
            if not self.local:
                raise ValueError("네이티브 보조 채팅은 아직 이 연결에 사용할 수 없습니다.")
            rows = self.store.attached_children(thread_id)
            for row in rows:
                row.update(chat_title_fields(row.get('name') or row.get('title'), '이름없는 채팅'), host=self.host)
            temporary = self.side_chats.operate(thread_id, 'read', {})
            if temporary.get('id'):
                rows.insert(0, {'id': temporary['id'], 'host': self.host, 'parentId': thread_id,
                                'title': "임시 보조 채팅", 'temporary': True})
            return {'parentId': thread_id, 'chats': rows}
        if action in ('create', 'create-temporary'):
            self._require_desktop_feature(thread_id)
            if not self.local:
                raise ValueError("보조 채팅은 현재 게이트웨이 컴퓨터를 지원합니다. SSH 원격 작업 공간은 아직 지원되지 않습니다.")
            # Follow only: creating a child must never resume or execute the parent.
            session = self.session(thread_id, attach=True)
            with session.condition:
                if not session.connected or not session.state:
                    raise ValueError('메인채팅의 실시간 구성이 확보되지 않았습니다. 연결이 완료될 때까지 기다린 후 다시 시도해 주세요.')
                snapshot = copy.deepcopy(session.state)
                settings = self._fork_settings(snapshot)
            if action == 'create-temporary':
                result = self.side_chats.operate(thread_id, 'create', body, snapshot, settings, self.catalog_reader)
                return {'id': result['id'], 'host': self.host, 'parentId': thread_id, 'temporary': True}
            permissions = snapshot.get('currentPermissions') or {}
            policy = permissions.get('sandboxPolicy') or {}
            if not settings.get('permissions') and policy.get('type'):
                modes = {'readOnly': 'read-only', 'workspaceWrite': 'workspace-write', 'dangerFullAccess': 'danger-full-access'}
                if policy['type'] not in modes:
                    raise ValueError("현재 권한 구성은 네이티브 보조 채팅을 지원하지 않습니다.")
                settings['sandbox'] = modes[policy['type']]
            identifier = body.get('creationId')
            if not isinstance(identifier, str):
                raise ValueError('잘못된 생성 요청 ID')
            uuid.UUID(identifier)
            # Share the existing durable mutation ledger. A lost fork response
            # must never turn a retry/reload into another persisted child.
            with self.message_lock:
                entry = self.message_actions.get(identifier)
                if entry:
                    if entry.get('action') != 'side-chat' or entry.get('source') != thread_id:
                        raise ValueError('동일한 작업 ID를 다른 채팅에서 사용할 수 없습니다.')
                    if entry.get('status') != 'created':
                        raise SideChatReceiptUnknown(SideChatReceiptUnknown.message)
                    return {'id': entry['id'], 'host': self.host, 'parentId': thread_id}
                entry = {'action': 'side-chat', 'source': thread_id, 'status': 'unknown', 'at': time.time()}
                self.message_actions[identifier] = entry
                self._save_actions()
                def created(child):
                    entry['id'] = child
                    self._save_actions()
                try:
                    child = fork_attached(self.catalog_reader.executable, self.codex_home,
                                          snapshot['cwd'], thread_id,
                                          (snapshot.get('title') or '이름없는 채팅')[:90] + ' · 보조 채팅',
                                          settings, created, isolated_home=self.host.startswith('codex:'),
                                          runtime_operation=lambda call: self._desktop_metadata_operation(
                                              snapshot['cwd'], call, SideChatReceiptUnknown.message,
                                              require_shared=True))
                except CreationUnavailable:
                    del self.message_actions[identifier]
                    self._save_actions()
                    raise
                except CreationError as exc:
                    raise SideChatReceiptUnknown(str(exc)) from exc
                except (KeyError, TypeError, ValueError) as exc:
                    # A malformed fork receipt must not turn an attempted mutation
                    # into a session-not-found or validation error on the HTTP route.
                    raise SideChatReceiptUnknown(SideChatReceiptUnknown.message) from exc
                entry.update(id=child, status='created')
                self._save_actions()
                self._invalidate_attached_threads(thread_id)
                return {'id': child, 'host': self.host, 'parentId': thread_id}
        # Temporary children keep their own explicit lifecycle; never fall back
        # here after a persistent fork with an uncertain result.
        result = self.side_chats.operate(thread_id, action, body, None, None, self.catalog_reader)
        if (self.local and isinstance(result, dict) and result.get('id') and
                result.get('cwd') and result.get('provider')):
            result['modelCatalogIdentity'] = self.catalog_reader.model_identity(result['cwd'], result['provider'])
        return result

    def side_attachment(self, thread_id, child, operation, *args):
        self.store.get(thread_id)
        return self.side_chats.attachment(thread_id, child, operation, *args)

    @operation(entry_only=True)
    def upload_thumb(self, thread_id, identifier, data, width, height):
        self.store.get(thread_id)
        return self.uploads.set_thumb(thread_id, identifier, data, width, height)

    def upload_preview(self, thread_id, identifier, variant='thumb'):
        self.store.get(thread_id)
        return self.uploads.preview(thread_id, identifier, variant)

    def session(self, thread_id, attach=True, background=False, force=False):
        uuid.UUID(thread_id)
        with self.lock:
            session = self.live.get(thread_id)
            if session is None:
                session = self.live[thread_id] = LiveSession(thread_id, question_skips=self.question_skips)
            session.touched = time.monotonic()
        self._load_session_origin(session)
        if background:
            if attach:
                self._refresh_async(session, force)
                self._refresh_saved_async(session)
            return session
        if attach and not session.connected:
            self._attach(session)
        def missing_history():
            return ((session.state is None and session.history_state is None) or session.activity_only
                    or (session.origin in ('cli', 'ide') and session.runtime == 'desktop' and session.saved_view is None))
        if missing_history():
            fallback = self._saved_history(session)
            if session.set_history(fallback, accept=lambda _: missing_history()):
                with session.condition:
                    session.activity_only = False
        return session

    def _load_session_origin(self, session):
        if session.origin_verified:
            return
        # Restored queued entries have no verified source until this read.
        # Keep SSH/SQLite IO outside the shared live-session lock.
        metadata = self.store.get(session.id)
        parent = self.store.attached_parent(session.id) if self.local and hasattr(self.store, 'attached_parent') else None
        with session.condition:
            session.origin = metadata.get("origin", "desktop")
            session.saved_cwd = metadata.get('cwd')
            session.saved_provider = metadata.get('model_provider')
            session.attached_parent = dict(parent, host=self.host) if parent else None
            session.origin_verified = True
            session.access = self._access(session.origin, session)
            session.observe_saved_title(metadata)

    def _saved_history(self, session):
        return self.store.history(session.id, turn_limit=session.history_limit, item_limit=session.timeline_limit)

    def _refresh_saved_async(self, session, receipts=False):
        # Local rollout reads are cheap enough to follow terminal writes without
        # repeating the slower owner discovery (or SSH) on every poll.
        if receipts:
            with self.submit_lock:
                unknown = tuple(sorted(k for k, v in self.submissions.items()
                                       if k.startswith(session.id + ':') and v.get('status') == 'unknown'))
            if not unknown:
                return
        if isinstance(self.store, RemoteStore):
            return
        with session.condition:
            if session.history_refreshing or self.closed.is_set():
                return
        refresh_times = False
        time_key = None
        if not receipts and session.connected:
            view = session.timeline_view()
            time_key = tuple((turn['id'], turn.get('status'), message['id'], message['kind'], message['role'])
                             for turn in view['turns'] if turn.get('actionable', True)
                             for message in turn['messages']
                             if message['role'] in ('user', 'assistant') and (message.get('timestamp') is None or
                                 message['role'] == 'assistant' and not message.get('model') and not (turn.get('_recordedReplyLabel') or {}).get('model'))
                             and isinstance(message.get('id'), str) and message['id'] and not message.get('_syntheticId'))
        with session.condition:
            if session.history_refreshing or self.closed.is_set():
                return
            if receipts:
                # Coalesce by unknown set / completed turn, with four reads
                # at most for delayed persistence. Never trust prepared turns.
                completed = tuple(t.get('turnId') for t in ordered_turns(session.state or {})
                                  if t.get('turnId') and t.get('status') in ('completed', 'interrupted', 'failed'))
                receipt_key = (unknown, completed[-1:])
                if receipt_key != session.history_receipt_key:
                    session.history_receipt_key = receipt_key
                    session.history_receipt_attempts = 0
                elif session.history_receipt_attempts >= 4 or time.monotonic() < session.history_retry_at:
                    return
                session.history_receipt_attempts += 1
            elif session.connected:
                # Live snapshots can omit clocks that are written later to the
                # native rollout. Reuse the bounded presentation, not message
                # text or poll sequence, to coalesce those evidence reads.
                if not time_key:
                    return
                if time_key != session.history_time_key:
                    session.history_time_key, session.history_time_attempts = time_key, 0
                elif session.history_time_attempts >= 4 or time.monotonic() < session.history_retry_at:
                    return
                session.history_time_attempts += 1
                refresh_times = True
            elif (session.connecting or session.saved_view is None or
                  time.monotonic() < session.history_retry_at):
                return
            session.history_refreshing = True
            attempts = session.history_receipt_attempts if receipts else session.history_time_attempts if refresh_times else 1
            session.history_retry_at = time.monotonic() + 2 ** attempts
        def refresh():
            try:
                with session.condition:
                    previous = session.history_state
                fallback = self._saved_history(session)
                session.set_history(fallback, accept=lambda candidate: session.history_state is previous and (
                    receipts or (refresh_times or not session.connected) and session.saved_view != candidate))
                self._reconcile_submissions(session)
            except (OSError, ValueError, KeyError, RemoteUnavailable, StoreUnavailable):
                pass
            finally:
                with session.condition:
                    session.history_refreshing = False
        threading.Thread(target=refresh, daemon=True).start()

    def _refresh_async(self, session, force=False):
        with session.condition:
            if (session.connected and not session.activity_only) or session.connecting or self.closed.is_set() or not self.observation_enabled():
                return
            if not force and time.monotonic() < session.retry_at and not session.activity_only:
                return
            # A CLI origin may keep writing its rollout after the first passive
            # read. Refresh saved turns while no runtime owns this viewer.
            needs_history = session.history_state is None or session.activity_only or (session.origin in ('cli', 'ide') and not session.connected)
            session.connecting = True
            session.owner_probe_inflight = True
            epoch = session.connection_epoch
            session.changed()
        def refresh():
            # Give a fast saved read priority, without making a slow/missing
            # remote history file a prerequisite for the original owner.
            history_ready = threading.Event()
            def attach_owner():
                history_ready.wait(.1)
                try:
                    self._attach(session)
                finally:
                    with session.condition:
                        session.owner_probe_inflight = False
                        session.changed()
            owner_worker = threading.Thread(target=attach_owner, daemon=True)
            owner_worker.start()
            try:
                if needs_history:
                    try:
                        with session.condition:
                            previous = session.history_state
                        fallback = self._saved_history(session)
                        if session.set_history(fallback, accept=lambda _: session.history_state is previous):
                            with session.condition:
                                session.history_retry_at = time.monotonic() + 2
                    except (OSError, ValueError, KeyError, RemoteUnavailable, StoreUnavailable):
                        # A missing saved rollout must not prevent a live snapshot.
                        logging.getLogger(__name__).warning("Saved history unavailable; trying desktop snapshot")
                    finally:
                        session.activity_only = False
            except Exception:
                logging.getLogger(__name__).exception("Background session read failed")
                with session.condition:
                    session.error = "세션을 읽지 못했습니다. 다시 연결하거나 게이트웨이 로그를 확인하세요.。"
            finally:
                history_ready.set()
                owner_worker.join()
                with session.condition:
                    session.connecting = False
                    # A retired probe must not reinstate its cooldown after an
                    # observed disconnect has invalidated this connection.
                    if session.connection_epoch == epoch:
                        now = time.monotonic()
                        session.retry_at = (0 if session.connected else now +
                                            (.5 if now < session.desktop_recovery_until else 15))
                    session.changed()
        threading.Thread(target=refresh, daemon=True).start()

    def _owner_absent(self, error, connected):
        if str(error) == 'no-client-found':
            return True
        if connected or not isinstance(error.__cause__, OSError):
            return False
        if isinstance(error.__cause__, (FileNotFoundError, ConnectionRefusedError)):
            return True
        if sys.platform != 'win32':
            try:
                Path(self.ipc.path).stat()
            except FileNotFoundError:
                return True
            except OSError:
                pass
        return False

    def _attach(self, session, timeout=1.5, *, shared_only=False):
        with session.condition:
            probe_sequence = session.owner_probe_sequence
            epoch = session.connection_epoch
        with session.attach_lock:
            if self.released_cli.contains(session.id):
                return
            if session.connected or self.closed.is_set() or not self.observation_enabled():
                return
            if isinstance(self.store, RemoteStore):
                try:
                    ssh_connection(self.store.alias).check()
                except RemoteUnavailable as exc:
                    with session.condition:
                        session.error = str(exc)
                        session.changed()
                    return
            try:
                self._load_session_origin(session)
            except (OSError, ValueError, KeyError, RemoteUnavailable, StoreUnavailable) as exc:
                # Metadata can fail after the transport preflight succeeds.
                # Keep passive maintenance alive and retry on its usual budget.
                with session.condition:
                    session.error = str(exc)
                    session.changed()
                return
            if self.host.startswith('codex:') and session.origin == 'desktop':
                with session.condition:
                    session.error = '此独立入口只接入原 VS Code / CLI 会话；桌面会话请使用默认入口。'
                    session.changed()
                return
            if session.origin == 'cli':
                # Source is the execution route. Passive reads never probe App
                # owners or resume a native thread; explicit activation does.
                with session.condition:
                    session.desktop_owner_probe = 'absent'
                    session.access = self._access(session.origin, session)
                return
            if session.origin in ('cli', 'ide'):
                with session.condition:
                    # A concurrent read may have completed this same discovery
                    # while we waited for attach_lock. Reuse only that overlap.
                    if (session.connection_epoch == epoch == session.owner_probe_epoch and
                            session.owner_probe_sequence != probe_sequence):
                        return
                    probe_epoch = session.connection_epoch
                ipc_connected = False
                try:
                    if sys.platform == 'win32' and self.owner_guard:
                        self.owner_guard(session.id)
                    self.ipc.connect()
                    if not self.observation_enabled():
                        self.suspend_observation()
                        return
                    ipc_connected = True
                    owner = self.ipc.owner(session.id, host=self.native_host)
                    if not isinstance(owner, str) or not owner:
                        raise IPCError('现有 Codex App 连接与此会话不匹配，未连接')
                    with session.condition:
                        if session.connection_epoch != probe_epoch:
                            return
                        session.owner = owner
                        session.revision = None
                        session.desktop_owner_probe = 'found'
                        session.discovering = True
                        session.access = self._access(session.origin, session)
                    self.ipc.follow(session.id, owner, host=self.native_host)
                    with session.condition:
                        session.condition.wait_for(lambda: session.connected or self.closed.is_set(), timeout=timeout)
                except IPCError as exc:
                    with session.condition:
                        if session.connection_epoch != probe_epoch:
                            return
                        session.discovering = False
                        absent = self._owner_absent(exc, ipc_connected)
                        if absent or session.origin == 'cli' and (not ipc_connected or
                                str(exc) == '桌面读取超时；尚未取得实时会话状态。'):
                            session.owner = None
                            session.desktop_owner_probe = 'absent'
                            session.error = None
                        else:
                            session.desktop_owner_probe = 'unknown'
                            session.error = ('VS Code 原会话未响应，尚未确认执行归属。请重新连接；如使用旧版 Codex 扩展，请先更新扩展。'
                                             if session.origin == 'ide' and str(exc) == '桌面读取超时；尚未取得实时会话状态。' else str(exc))
                        session.access = self._access(session.origin, session)
                        session.changed()
                with session.condition:
                    if session.connection_epoch == probe_epoch:
                        session.owner_probe_epoch = probe_epoch
                        session.owner_probe_sequence += 1
                return
            try:
                # Owners answer a follow with a fresh snapshot. This also works
                # for remote/background owners absent from owner-discovery.
                if not shared_only:
                    self.ipc.connect()
                if not self.observation_enabled():
                    self.suspend_observation()
                    return
                owner = None
                if shared_only:
                    owner = self.ipc.owner(session.id, host=self.native_host, shared_only=True)
                elif self.ipc.hosted and self.native_host == 'local':
                    owner = self.ipc.owner(session.id, host=self.native_host, legacy_discovery=False)
                with session.condition:
                    session.owner = owner
                    session.revision = None
                    session.discovering = True
                self.ipc.follow(session.id, owner, host=self.native_host)
                with session.condition:
                    session.condition.wait_for(lambda: session.connected or self.closed.is_set(), timeout=timeout)
                    # Keep following: a cold chat can publish after this short
                    # wait. Missing live state does not make saved history fail.
            except IPCError as exc:
                with session.condition:
                    session.discovering = False
                    session.connected = False
                    if (self._uses_shared_desktop_rebuild(session) and not self.ipc.client_id and
                            not session.desktop_stream_error):
                        session.rebuild_recommended = True
                    session.error = None if session.origin in ('cli', 'ide') else str(exc)
                    session.access = self._access(session.origin, session)
                    session.changed()

    def desktop_connection_ready(self):
        """Only native connection evidence counts; config and a GUI PID do not."""
        if not self.local or not self.observation_enabled():
            return False
        from bridge.clients.codex.desktop_runtime import hosted_endpoint
        try:
            # A ready record is published only after the App's native handshake.
            # Verify the complete live generation and its private endpoint.
            endpoint = hosted_endpoint(self.codex_home)
            if endpoint is not None:
                with self.ipc.lock:
                    return bool(self.ipc.socket and self.ipc.client_id and self.ipc.hosted and
                        self.ipc.path == endpoint['path'] and
                        self.ipc.hosted_generation == endpoint['generation'])
        except (OSError, ValueError, KeyError, TypeError):
            return False
        with self.ipc.lock:
            if not self.ipc.socket or not self.ipc.client_id:
                return False
        with self.lock:
            sessions = list(self.live.values())
        return any(session.origin == 'desktop' and session.runtime == 'desktop' and session.connected
                   for session in sessions)

    def desktop_restart_recommended(self):
        with self.lock:
            return any(session.desktop_restart_recommended and not session.connected
                       for session in self.live.values())

    def reconnect_session(self, thread_id, *, rebuild=False):
        # Join duplicate phone reconnects before they queue behind the host gate.
        # Only connection reads are shared; writes keep their existing receipts.
        key = (thread_id, rebuild)
        with self.lock:
            pending = self.reconnect_pending.get(key)
            if pending is None:
                pending = self.reconnect_pending[key] = Future()
                leader = True
            else:
                leader = False
        if not leader:
            return pending.result()
        try:
            result = self.rebuild_connection(thread_id) if rebuild else self.activate(thread_id)
            pending.set_result(result)
            return result
        except Exception as exc:
            pending.set_exception(exc)
            raise
        finally:
            with self.lock:
                self.reconnect_pending.pop(key, None)

    def _rebuild_desktop_transport(self):
        # Caller holds the host operation gate: wait for writes before replacing
        # this follower, and never replay an operation whose result is unknown.
        self.ipc.reconnect()
        with self.lock:
            sessions = list(self.live.values())
        for followed in sessions:
            if followed.runtime == 'desktop':
                with followed.condition:
                    followed.last_activation = None
                    followed.retry_at = 0

    def _recover_desktop_transport(self):
        if not self.ipc.endpoint_changed():
            return
        gate = self.accounts.gate if self.accounts is not None else None
        if gate is not None and not gate.acquire(timeout=0):
            return
        try:
            # Do not replace a follower during a write or replay its result.
            # A newly prepared native route may coexist with a stale legacy
            # socket that never closes; passive reads must notice that change.
            if self.ipc.endpoint_changed():
                self._rebuild_desktop_transport()
        finally:
            if gate is not None:
                gate.release()

    def _uses_shared_desktop_rebuild(self, session):
        return (sys.platform == 'linux' and self.host == 'local' and session.origin == 'desktop' and
                self.ipc.codex_home is not None and self.accounts is not None)

    @operation
    def rebuild_connection(self, thread_id):
        session = self.session(thread_id, attach=False, background=True)
        if session.origin != 'desktop' or self.host != 'local':
            raise IPCError('此会话不使用桌面连接，请使用继续会话。')
        if self._uses_shared_desktop_rebuild(session):
            return self._rebuild_shared_desktop(session)
        if self.ipc.hosted and self.ipc.socket and not self.ipc.endpoint_changed():
            # A cold thread does not invalidate the verified shared runtime.
            # Retry its owner and explicit activation without dropping siblings.
            with session.condition:
                session.last_activation = None
            return self.activate(thread_id)
        # The host operation gate drains pending writes before this read-only
        # follower connection is replaced. Native tasks keep their original owner.
        rebuilt = False
        try:
            self._rebuild_desktop_transport()
            rebuilt = True
            return self.activate(thread_id, _transport_rebuilt=True)
        except IPCError as exc:
            with session.condition:
                if session.connected:
                    return session
                if session.desktop_stream_error:
                    session.error = session.desktop_stream_error
                    raise IPCError(session.error) from exc
                session.rebuild_recommended = True
                session.desktop_restart_recommended = True
                session.error = ('已重建网关连接，但原桌面会话仍未恢复。可在应用管理中核对任务后重启 Codex；操作未发送。'
                                 if rebuilt else '尚未连接原桌面会话。可再次重建连接；若仍失败，可在应用管理中核对任务后重启 Codex。')
                session.changed()
                raise IPCError(session.error) from exc

    def _rebuild_shared_desktop(self, session):
        """Prepare the shared owner if needed, then follow this exact thread."""
        with session.condition:
            session.activating = True
            session.desktop_restart_recommended = False
            session.changed()
        try:
            try:
                self.ipc.connect(shared_only=True)
            except IPCError:
                self.accounts.prepare_shared_desktop_reconnect()
                try:
                    self.ipc.connect(shared_only=True)
                except IPCError as exc:
                    raise IPCError(self.accounts.desktop_preparation.get('reason') or str(exc)) from exc
            with session.condition:
                if session.connected and not self.ipc.is_shared_owner(session.owner):
                    self._invalidate(session, None, runtime='desktop')
                session.last_activation = None
            self.activate(session.id, _transport_rebuilt=True, _shared_only=True)
            with session.condition:
                if session.connected and self.ipc.is_shared_owner(session.owner):
                    return session
            raise IPCError(SHARED_DESKTOP_UNAVAILABLE)
        except (IPCError, OSError, ValueError) as exc:
            with session.condition:
                session.error = session.desktop_stream_error or str(exc)
                session.rebuild_recommended = not session.desktop_stream_error
                raise IPCError(session.error) from exc
        finally:
            with session.condition:
                session.activating = False
                session.changed()

    @staticmethod
    def _record_cli_follow_error(session, error):
        with session.condition:
            session.error = str(error)
            session.cli_recovery = getattr(error, 'details', None)
            session.changed()

    def _verify_cli_submission_account(self, session):
        # Recheck at dispatch admission, regardless of a turn ending after
        # connection lookup. Existing task answers take their own guarded path.
        try:
            self._recover_cli_environment(session.id, follow_account=True)
        except IPCError as error:
            self._record_cli_follow_error(session, error)
            raise
        with session.condition:
            if session.cli_recovery is not None:
                session.cli_recovery = session.error = None
                session.changed()

    @operation
    def activate(self, thread_id, *, allow_ide_resume=True, _transport_rebuilt=False, _cli_recovery=None, _expected_cli=None,
                 _defer_cli_account=False, _shared_only=False):
        """Explicit phone operation only; reads and notification watches never navigate."""
        from bridge.clients.codex.daemon_network import CliProviderMismatch
        if _cli_recovery is None and not _shared_only:
            record = self._cli_recovery_record()
            plan = record.get('providerTarget')
            if (plan and plan['before']['id'] == thread_id and record.get('phase') == 'complete'
                    and record.get('providerPhase') == 'authorized'):
                return self._activate_cli_recovery(thread_id, plan)
        # Activation checks the owner without preparing display history.
        session = self.session(thread_id, attach=False, background=True)
        if not _shared_only:
            self._refresh_async(session)
        attach_options = {'shared_only': True} if _shared_only else {}
        with session.condition:
            if session.desktop_stream_error and not session.connected:
                raise IPCError(session.desktop_stream_error)
        if self.host.startswith('codex:') and self.store.get(thread_id).get('origin') == 'desktop':
            raise ValueError('此独立入口只接入原 VS Code / CLI 会话')
        with session.activation_lock:
            self.released_cli.set(thread_id, False)
            follow_account = _cli_recovery is None and _expected_cli is None
            environment_checked = not follow_account or session.runtime == 'cli'
            with session.condition:
                state = session.state or {}
                idle_cli = ((state.get('threadRuntimeStatus') or {}).get('type') == 'idle'
                            and not session.pending_requests() and (state.get('goal') or {}).get('status') != 'active'
                            and not any(turn.get('status') == 'inProgress' for turn in ordered_turns(state)))
            # A running task must retain its stop/approval/Goal controls even
            # while connection configuration is waiting for a safe recovery.
            if follow_account and environment_checked and (not session.connected or idle_cli and not _defer_cli_account):
                try:
                    environment_checked = self._recover_cli_environment(thread_id, defer_start=True, follow_account=follow_account) is not False
                except IPCError as error:
                    self._record_cli_follow_error(session, error)
                    raise
                with session.condition:
                    if session.cli_recovery is not None:
                        session.cli_recovery = session.error = None
                        session.changed()
            endpoint_changed = not _transport_rebuilt and session.runtime == 'desktop' and self.ipc.endpoint_changed()
            replace_transport = endpoint_changed or (not _transport_rebuilt and session.runtime == 'desktop' and
                not self.ipc.hosted and not session.connected and session.rebuild_recommended)
            if session.connected and not replace_transport:
                return session
            with session.condition:
                session.activating = True
                session.changed()
            try:
                # VS Code can replace the public router without closing an old
                # follower socket. Re-entering a chat must not trust that socket's
                # cached connected snapshot. A prior owner disconnect also gets
                # one fresh connection, including on Windows named pipes.
                if replace_transport:
                    if endpoint_changed and session.connected:
                        # Another router can coexist with a still-working owner.
                        # Ask for a current snapshot before abandoning that route.
                        with session.condition:
                            session.connected = False
                        self._attach(session, **attach_options)
                        if session.connected:
                            return session
                    self._rebuild_desktop_transport()
                    _transport_rebuilt = True
                if session.connected:
                    return session
                # Reuse this in-flight passive owner probe once. If none is
                # running, the explicit action performs its own fresh probe.
                with session.condition:
                    probe_inflight = session.owner_probe_inflight
                if probe_inflight:
                    with session.condition:
                        # One cold probe can use socket 5s + initialize 6s +
                        # owner 7s + snapshot 1.5s. Bound this wait if queued too.
                        ready = session.condition.wait_for(
                            lambda: not session.owner_probe_inflight or session.connected or self.closed.is_set(),
                            timeout=20 if session.origin in ('cli', 'ide') else 8)
                    if not ready:
                        raise IPCError('桌面连接检查未完成，请稍后重试。')
                    if _transport_rebuilt and not session.connected:
                        # A probe for the retired transport can finish without
                        # checking this new connection. Reprobe before navigating.
                        self._attach(session, **attach_options)
                else:
                    self._attach(session, **attach_options)
                if session.connected:
                    return session
                if session.origin == 'ide' and not allow_ide_resume:
                    raise IPCError(session.error or 'VS Code 原会话尚未连接。若编辑器已关闭，请主动继续此会话以启用后台接续。')
                if session.origin == 'ide' and session.desktop_owner_probe != 'absent':
                    raise IPCError(session.error or '正在等待原 Codex App 会话快照；未启动 CLI 后台服务。')
                if self.closed.is_set():
                    raise IPCError('网关正在停止；操作未发送，请稍后重试。')
                if session.origin in ('cli', 'ide'):
                    with session.attach_lock:
                        with session.condition:
                            if session.connected:
                                return session
                            if session.origin == 'ide' and session.desktop_owner_probe != 'absent':
                                raise IPCError(session.error or '正在等待原 Codex App 会话快照；未启动 CLI 后台服务。')
                            session.native_attaching = True
                        try:
                            try:
                                if not environment_checked:
                                    self._recover_cli_environment(session.id, follow_account=follow_account)
                                if _cli_recovery:
                                    plan, before_resume = _cli_recovery
                                    state = self.cli_sessions.attach(session.id, explicit=True,
                                        target_provider=plan['provider'] if plan['provider'] != plan['before']['modelProvider'] else None,
                                        expected_identity=plan['before'], before_resume=before_resume)
                                else:
                                    released = self._cli_recovery_record()
                                    expected = _expected_cli or (released.get('releasedThread') if released.get('purpose') == 'release'
                                                and released.get('phase') == 'complete'
                                                and (released.get('releasedThread') or {}).get('id') == session.id else None)
                                    state = (self.cli_sessions.attach(session.id, explicit=True, expected_identity=expected)
                                             if expected else self.cli_sessions.attach(session.id, explicit=True))
                            except AppServerError as exc:
                                raise (CliProviderMismatch.from_native(exc) or IPCError(str(exc))) from exc
                            self._cli_state(session.id, state)
                            if not session.connected:
                                raise IPCError('CLI 会话尚未恢复；操作未发送，请重试继续会话。')
                            return session
                        finally:
                            with session.condition:
                                session.native_attaching = False
                if session.last_activation is not None and time.monotonic() - session.last_activation < 20:
                    raise IPCError(session.error or '桌面仍在加载此聊天；操作未发送，请稍后重试。')
                if _shared_only:
                    # Do not open a deep link after losing the shared owner:
                    # the desktop handler could otherwise launch an ordinary App.
                    self.ipc.connect(shared_only=True)
                session.last_activation = time.monotonic()
                try:
                    open_in_desktop(session.id, self.host)
                except (OSError, CreationError, subprocess.SubprocessError) as exc:
                    raise IPCError('无法在电脑 Codex 中加载此聊天；操作未发送，请检查 Codex 是否已安装并运行。') from exc
                deadline = time.monotonic() + 20
                while not session.connected and not self.closed.is_set() and time.monotonic() < deadline:
                    self._attach(session, timeout=.75, **attach_options)
                    if not session.connected:
                        self.closed.wait(.25)
                if not session.connected:
                    raise IPCError('桌面仍在加载此聊天；操作未发送，请稍后重试。')
                return session
            except IPCError as exc:
                with session.condition:
                    session.rebuild_recommended = not session.desktop_stream_error and session.origin == 'desktop' and self.host == 'local'
                    if session.desktop_stream_error:
                        session.error = session.desktop_stream_error
                        session.desktop_restart_recommended = False
                    elif _shared_only:
                        session.error = str(exc)
                    elif session.rebuild_recommended and _transport_rebuilt:
                        session.desktop_restart_recommended = True
                        session.error = '已重建网关连接，但原桌面会话仍未恢复。可在应用管理中核对任务后重启 Codex；操作未发送。'
                    else:
                        session.error = ('桌面执行连接尚未恢复，建议点击“重建连接”。操作未发送。'
                                         if session.rebuild_recommended else str(exc))
                    session.cli_recovery = getattr(exc, 'details', None)
                    error = session.error
                raise IPCError(error) from exc
            finally:
                with session.condition:
                    session.activating = False
                    session.changed()

    def _event(self, message):
        if message.get("method") == "client-status-changed":
            params = message.get("params", {})
            if params.get("status") == "disconnected":
                with self.lock:
                    sessions = list(self.live.values())
                for session in sessions:
                    if (session.owner == params.get("clientId") and
                            (not params.get('conversationId') or params.get('hostId') == self.native_host
                             and params['conversationId'] == session.id)):
                        self._invalidate(session, "桌面会话连接已断开，正在等待重连", runtime='desktop',
                                         owner=params.get("clientId"), reason='desktop_client_disconnected')
            # Owner changes can make previously unanswered probes available.
            self.notification_cursor = 0
            self.notification_boundary.clear()
            self.notification_event.set()
            return
        if message.get("method") != "thread-stream-state-changed":
            return
        params = message.get("params", {})
        if not isinstance(params, dict):
            return
        if params.get("hostId") != self.native_host:
            return
        with self.lock:
            session = self.live.get(params.get("conversationId"))
        if session is None or self.released_cli.contains(session.id):
            return
        change = params.get("change", {})
        with session.condition:
            if session.origin in ('cli', 'ide') and (session.native_attaching or session.runtime == 'cli' and session.connected):
                return
            if session.origin in ('cli', 'ide') and session.desktop_owner_probe != 'found':
                return
            if session.discovering and session.owner is None and session.origin not in ('cli', 'ide') and isinstance(change, dict) and change.get("type") == "snapshot" and isinstance(change.get('conversationState'), dict) and change['conversationState'].get('id') == session.id:
                session.owner = message.get("sourceClientId")
                session.discovering = False
            if not session.owner or message.get("sourceClientId") != session.owner:
                return
            reason = 'snapshot_invalid'
            try:
                validate_stream_version(message.get('version'))
                if not isinstance(change, dict):
                    raise StreamCompatibilityError('Missing desktop stream change')
                if type(change.get('revision')) is not int or change['revision'] < 0:
                    if message.get('version') not in KNOWN_STREAM_VERSIONS:
                        raise StreamCompatibilityError('Desktop stream revision format changed')
                    raise ValueError('Missing revision')
                if change.get("type") == "snapshot":
                    state = change["conversationState"]
                elif change.get("type") == "patches":
                    if message.get('version') not in KNOWN_STREAM_VERSIONS and (
                            not isinstance(change.get('patches'), list) or type(change.get('baseRevision')) is not int):
                        raise StreamCompatibilityError('Desktop stream patch format changed')
                    if session.revision is None or change.get("baseRevision") != session.revision:
                        reason = 'revision_mismatch'
                        raise ValueError("Revision mismatch")
                    state = apply_patches(session.state, change["patches"])
                else:
                    if message.get('version') not in KNOWN_STREAM_VERSIONS:
                        raise StreamCompatibilityError('Unknown desktop stream change')
                    return
                if not isinstance(state, dict) or state.get('id') != session.id:
                    reason = 'thread_id_mismatch'
                    raise ValueError("Session mismatch")
                validate_stream_state(message.get('version'), state)
                previous_cwd = session.state.get('cwd') if session.connected and session.state else None
                if session.origin in ('cli', 'ide') and (state.get('hostId', self.native_host) != self.native_host or
                        not session.saved_cwd or not session.saved_provider or
                        state.get('modelProvider') != session.saved_provider or
                        not (previous_cwd and previous_cwd == state.get('cwd') or
                             same_cwd(session.saved_cwd, state.get('cwd'), self.local and sys.platform == 'win32'))):
                    reason = 'owner_identity_mismatch'
                    raise ValueError("CLI owner identity mismatch")
                newly_connected = not session.connected or session.runtime != 'desktop'
                probe = session.desktop_saved_tail_probe
                if probe and probe[1] and not self._desktop_snapshot_behind(state, probe[1]):
                    # 확인이 끝난 저장 기록은 원본에서 되돌린 뒤 다시 붙이지 않는다.
                    session.desktop_saved_tail_probe = (probe[0], {})
                session.state = state
                if change.get("type") == "snapshot":
                    session.approval_snapshot_sequence += 1
                session.revision = change["revision"]
                session.runtime = 'desktop'
                session.discovering = False
                session.connected = True
                session.rebuild_recommended = False
                session.desktop_restart_recommended = False
                session.error = None
                session.desktop_stream_error = None
                version = message.get('version')
                if version not in KNOWN_STREAM_VERSIONS and session.desktop_stream_version != version:
                    logging.getLogger(__name__).info('Codex stream structurally compatible version=%s', version)
                session.desktop_stream_version = version
                session.access = self._access(session.origin, session)
                session.changed()
                if newly_connected:
                    logging.getLogger(__name__).info(
                        "Codex connection transition thread=%s cause=desktop_owner_attached", session.id)
                with self.lock:
                    self.notification_dirty.add(session.id)
                self.notification_event.set()
            except StreamCompatibilityError:
                session.connected = False
                session.revision = None
                session.rebuild_recommended = False
                session.desktop_restart_recommended = False
                if not session.desktop_stream_error:
                    logging.getLogger(__name__).warning('Codex stream contract rejected; Bridge update required')
                session.desktop_stream_error = 'Codex 会话同步格式已变化，请更新 Bridge；历史和草稿仍可查看。'
                session.error = session.desktop_stream_error
                session.access = self._access(session.origin, session)
                session.changed()
            except (ValueError, KeyError, IndexError, TypeError, AttributeError):
                logging.getLogger(__name__).info(
                    "Codex connection transition thread=%s cause=%s", session.id, reason)
                session.connected = False
                session.revision = None
                session.error = "现有 Codex App 连接与此会话不匹配，未连接" if session.origin in ('cli', 'ide') else "同步状态发生变化，正在重新读取桌面快照"
                session.changed()

    def _invalidate(self, session, message, runtime=None, owner=None, reason=None, epoch=None):
        with session.condition:
            if (runtime is not None and session.runtime != runtime) or (owner is not None and session.owner != owner):
                return
            if epoch is not None and session.connection_epoch != epoch:
                return
            if session.connected and reason:
                logging.getLogger(__name__).info(
                    "Codex connection transition thread=%s cause=%s", session.id, reason)
            session.connected = False
            session.connection_epoch += 1
            if reason in ('desktop_ipc_disconnected', 'desktop_client_disconnected'):
                # The old route's successful read is no longer a reason to
                # delay recovery. Allow two ordinary maintenance passes while
                # the native router and original owners register again.
                session.retry_at = 0
                session.desktop_recovery_until = time.monotonic() + 6
            session.rebuild_recommended = session.origin == 'desktop' and self.host == 'local'
            session.revision = None
            if session.origin in ('cli', 'ide') and session.runtime == 'desktop':
                session.owner = None
                session.desktop_owner_probe = None
            session.error = message
            session.access = self._access(session.origin, session)
            session.changed()

    def _disconnected(self):
        self.notification_cursor = 0
        self.notification_boundary.clear()
        self.notification_event.set()
        with self.lock:
            sessions = list(self.live.values())
        for session in sessions:
            if session.origin not in ('cli', 'ide') or session.desktop_owner_probe == 'found':
                self._invalidate(session, "桌面 App 连接已断开，正在等待重连", runtime='desktop',
                                 reason='desktop_ipc_disconnected')

    def suspend_observation(self):
        """Release only desktop followers; native/CLI tasks and saved state survive."""
        with self.ipc.connect_lock:
            self.ipc.close()
        for source in list(self.remote_bridges.values()):
            source.suspend_observation()

    def _maintain_session(self, session):
        # Desktop's automatic naming can update the local index without
        # publishing another conversation patch. Only read the open chat.
        with session.condition:
            source = (session.state if session.connected else session.history_state or session.state) or {}
            now = time.monotonic()
            read_title = (self.local and session.viewers > 0 and session.origin_verified and session.origin == 'desktop'
                          and not session.saved_title and default_chat_title(source)
                          and now >= session.next_title_read)
            if read_title:
                session.next_title_read = now + 3
        if read_title:
            try:
                session.observe_saved_title(self.store.get(session.id))
            except (KeyError, StoreUnavailable):
                pass
        with self.submit_lock:
            queued = [(k, dict(v)) for k, v in self.submissions.items()
                      if k.startswith(session.id + ":") and v["status"] == "queued"
                      and (not v.get('queueInputError') or v.get('cliRelease'))]
        with session.condition:
            idle = session.queue_idle()
        has_queued = bool(queued)
        if queued and idle:
            for paused_key, paused in queued:
                if paused.get('cliRelease'):
                    self._settle_scope_queued(session, paused_key)
            account = self._management_identity(session.id, refresh=True) if any(row.get('queueAccount') for _, row in queued) else ''
            with self.submit_lock:
                queued = [(key, dict(row)) for key, row in self._account_submissions(session.id, account)
                          if row['status'] == 'queued' and not row.get('cliRelease') and not row.get('queueInputError')]
            if queued:
                key, entry = queued[0]
                try:
                    self._send_queued(session, key, entry)
                except Exception:
                    pass  # Unknown outcomes stay recorded and are never automatically replayed.
        if (session.viewers > 0 or queued or session.watched) and not session.connected:
            if session.activity_only and session.viewers == 0 and not queued:
                if time.monotonic() >= session.retry_at:
                    with session.condition:
                        now = time.monotonic()
                        session.retry_at = now + (.5 if now < session.desktop_recovery_until else 15)
                    self._attach(session, timeout=0)
            else:
                self._refresh_async(session)
        elif session.viewers == 0 and not has_queued and not session.watched and time.monotonic() - session.touched > 300:
            # A list refresh keeps the owner follower alive, without extending
            # the lifetime of the closed chat's presentation caches.
            with self.lock:
                if (self.live.get(session.id) is not session or session.viewers or session.watched
                        or time.monotonic() - session.touched <= 300):
                    return
                sidebar_active = session.sidebar_touched is not None and time.monotonic() - session.sidebar_touched <= 300
                if not sidebar_active:
                    del self.live[session.id]
            if sidebar_active:
                session.release_idle_views()
                return
            if (session.connected or session.discovering) and session.runtime != "cli":
                try:
                    self.ipc.follow(session.id, session.owner, False, host=self.native_host)
                except IPCError:
                    pass

    def _maintain(self):
        delay = 3
        while not self.closed.wait(delay):
            try:
                if not self.observation_enabled():
                    continue
                if isinstance(self.store, RemoteStore):
                    current = self.hosts.hosts(cached=True).get(self.host)
                    if current and current['alias'] == self.store.alias:
                        retry_ssh(self.store.alias, manual=False)
                if self.accounts is not None:
                    try:
                        self.accounts.check_ready()
                    except ValueError:
                        continue
                self._recover_desktop_transport()
                with self.lock:
                    sessions = list(self.live.values())
                for session in sessions:
                    try:
                        self._maintain_session(session)
                    except Exception:
                        # 单个会话维护异常（例如原会话消失导致 store.get 抛 KeyError）
                        # 不得中断其他会话维护或杀死后台线程。
                        logging.getLogger(__name__).exception("后台维护会话 %s 失败", session.id)
                recovering = any(not session.connected and time.monotonic() < session.desktop_recovery_until
                                 for session in sessions)
                if self.local:
                    history_memory.idle()
                delay = 3 if self.ipc.client_id or recovering else min(30, delay * 2)
            except Exception:
                # 远程主机探测等外层瞬时异常同样不应终止后台维护循环。
                logging.getLogger(__name__).exception("后台维护循环迭代失败")

    def _target(self, thread_id, *, defer_cli_account=False):
        if self.released_cli.contains(thread_id):
            raise IPCError('CLI 连接已释放，请点击继续会话重新连接')
        options = {'_defer_cli_account': True} if defer_cli_account else {}
        session = self.activate(thread_id, allow_ide_resume=False, **options)
        with session.condition:
            if not session.connected or not session.owner:
                raise IPCError(session.error or "먼저 바탕화면으로 이동해주세요 App 이 채팅을 열어보세요")
        return session

    @operation
    def _call(self, session, method, params, timeout=30, *, reviewed_request=None, before_write=None):
        with session.condition:
            if session.desktop_stream_error:
                raise IPCError(session.desktop_stream_error)
            target, runtime = session.owner, session.runtime
            epoch = getattr(session, 'connection_epoch', None)
            if not target or not getattr(session, 'connected', True):
                raise IPCError(getattr(session, 'error', None) or CHAT_RECONNECT_ERROR)
            native = self.cli_sessions if runtime == 'cli' else None
        if before_write:
            before_write()
        # The existing desktop owner retains this thread's provider and credentials.
        # A newly selected default account must not gate unrelated existing providers.
        if runtime == "cli":
            try:
                if reviewed_request is not None:
                    return native.call(session.id, method, params, timeout=timeout, reviewed_request=reviewed_request)
                return native.call(session.id, method, params, timeout=timeout)
            except AppServerError as exc:
                raise IPCError(str(exc)) from exc
        try:
            return self.ipc.request(method, {"conversationId": session.id, **params}, target=target, host=self.native_host, timeout=timeout)["result"]
        except IPCError as exc:
            if str(exc) in ('no-client-found', 'client-disconnected', 'server-closed', 'request-timeout') or str(exc).startswith(
                    ('桌面连接已断开', '桌面响应超时')):
                self._invalidate(session, "데스크톱 실행 연결을 사용할 수 없습니다. 연결을 다시 구축해 보세요. 확인되지 않은 작업은 자동으로 다시 전송되지 않습니다.",
                                 runtime='desktop', owner=target, epoch=epoch, reason='desktop_owner_unavailable')
            raise

    def _save_ledger(self):
        # Keep accepted or uncertain submissions durable across process restarts.
        target = self.ledger_path.with_suffix(".tmp")
        target.write_text(json.dumps(self.submissions, ensure_ascii=False), encoding='utf-8')
        target.chmod(0o600)
        target.replace(self.ledger_path)

    def _restore_queued(self, key, *, input_error=None):
        with self.submit_lock:
            entry = self.submissions.get(key)
            if not entry or entry.get('status') != 'unknown':
                return
            self.submissions[key] = {**entry, 'status': 'queued'}
            if input_error is not None:
                self.submissions[key]['queueInputError'] = input_error
            try:
                self._save_ledger()
            except Exception:
                self.submissions[key] = entry
                raise

    def _draft_account_identity(self, view):
        provider = view.get('provider')
        if not isinstance(provider, str) or not provider:
            return ''
        if not self.local:
            alias = self.cli_sessions.alias
            if not alias:
                return ''
            home = str(self.cli_sessions.remote_home) if self.cli_sessions.remote_home else None
            key = (self.host, alias, home, provider)
            with self._draft_remote_lock:
                cached = self._draft_remote_cache.get(key)
                if cached and time.monotonic() - cached[0] < 30:
                    return cached[1]
                if key in self._draft_remote_pending:
                    return cached[1] if cached else ''
                self._draft_remote_pending.add(key)
            threading.Thread(target=self._probe_remote_draft_identity,
                             args=(key, alias, home, provider), daemon=True,
                             name='remote-draft-identity').start()
            return cached[1] if cached else ''
        try:
            if provider in ('openai', 'bridge_api') and self.accounts:
                with self.accounts.lock:
                    if self.accounts.active_matches():
                        row = self.accounts.row(self.accounts.index['activeId'])
                        if row['kind'] == 'api':
                            key = json.loads((self.accounts.directory(row['id'])/'api.json').read_text(encoding='utf-8')).get('key')
                            return draft_identity('codex', self.host, provider, row['id'], row['baseUrl'], key) if key else ''
                        return draft_identity('codex', self.host, provider, 'chatgpt', row['id'])
            owner = codex_account_identity(self.codex_home, provider)
            return draft_identity('codex', self.host, provider, owner) if owner else ''
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            pass
        return ''

    def _probe_remote_draft_identity(self, key, alias, home, provider):
        try:
            source = source_text('features/accounts/draft_identity.py')
            source += '\nimport json, os\nfrom pathlib import Path\n'
            source += 'request = ' + payload({'home': home, 'provider': provider}) + '\n'
            source += 'home = request["home"] or os.environ.get("CODEX_HOME") or str(Path.home()/".codex")\n'
            source += 'print(json.dumps({"identity": codex_account_identity(home, request["provider"])}))\n'
            owner = ssh_read(alias, source, timeout=12).get('identity')
            identity = draft_identity('codex', key[0], provider, owner) if owner else ''
        except (OSError, ValueError, RemoteUnavailable, KeyError, TypeError):
            identity = ''
        with self._draft_remote_lock:
            self._draft_remote_cache[key] = (time.monotonic(), identity)
            self._draft_remote_pending.discard(key)
        return identity

    def view(self, thread_id, attach=True, background=False, force=False):
        session = self.session(thread_id, attach=attach, background=background, force=force)
        goal_available = self._refresh_session_goal(session)
        with session.condition:
            session.access = self._access(session.origin, session)
        view = session.view()
        if linux_permissions.enabled(self.native_host):
            view["linuxPermissionChecks"] = True
            with session.condition:
                if session.connected:
                    view["permissionMode"] = linux_permissions.current_mode(session.state)
        view["host"] = self.host
        view['draftAccountIdentity'] = self._draft_account_identity(view)
        view["hostLabel"] = self.host_label
        if self.host == 'local' and session.origin not in ('cli', 'ide'):
            cwd = view.get('cwd')
            provider = view.get('provider')
            if cwd:
                try:
                    identity = (self.catalog_reader.model_identity(cwd, provider) if provider else
                                self.catalog_reader.model_identity(cwd, provider, require_verified=True))
                    if identity:
                        view['modelCatalogIdentity'] = identity
                except (OSError, ValueError, KeyError):
                    pass
        view["goalTransport"] = 'cli' if session.connected and session.runtime == 'cli' else self.goal_transport
        view["goalRuntimeAvailable"] = goal_available
        view["goalActivationIds"] = sorted(self._goal_activation_ids(thread_id))
        with session.condition:
            source = session.state if session.connected else session.history_state or session.state
            artifacts = artifact_paths(source or {}, self.store.home) if self.local else {}
        view["files"] = [{"id": k, "name": v["name"], "reference": v["reference"], "references": v["references"], "image": v["image"]} for k, v in artifacts.items()]
        view['files'] = visualization_files(source or {}, host_file_links(source or {}, view['files']))
        self._overlay_native_goal(session, thread_id, view)
        self._submission_meta(session, view)
        view["forkedFrom"] = self._fork_origin(thread_id)
        return view

    def _latest_created_goal_objective(self, thread_id):
        with self.submit_lock:
            commands = [v for k, v in self.goal_commands.items()
                        if k.startswith(thread_id + ":") and v.get("action") == "create"]
        latest = max(commands, key=lambda v: v.get("at", 0), default=None)
        return (latest or {}).get("objective", "")

    def _cancelled_goal_objective(self, thread_id, objective=None):
        """Return true when the newest ledger entry for this objective was cancelled."""
        objective_key = (objective or "").strip()
        if not objective_key:
            return False
        with self.submit_lock:
            entries = []
            for key, value in self.goal_commands.items():
                if key.startswith(thread_id + ":") and (value.get("workMode") == "goal" or value.get("action") == "cancel") and value.get("objective", "").strip() == objective_key:
                    entries.append({**value, 'goalCancelled': value.get('goalCancelled', value.get('action') == 'cancel')})
            for key, value in self.submissions.items():
                if key.startswith(thread_id + ":") and value.get("workMode") == "goal" and value.get("text", "").strip() == objective_key:
                    entries.append(value)
        latest = max(entries, key=lambda v: v.get("at", 0), default=None)
        return bool(latest and latest.get("goalCancelled"))

    def _reconcile_submissions(self, session):
        with self.submit_lock:
            if not any(k.startswith(session.id + ':') and v.get('status') == 'unknown'
                       for k, v in self.submissions.items()):
                return
        with session.condition:
            saved = session.history_state
            if saved and saved.get('hostId', self.native_host) != self.native_host:
                return
            identifiers = persisted_submission_ids(saved, session.id)
        if not identifiers:
            return
        with self.submit_lock:
            keys = (session.id + ':' + identifier for identifier in identifiers)
            changed = {key: self.submissions[key] for key in keys
                       if self.submissions.get(key, {}).get('status') == 'unknown'}
            if not changed:
                return
            for entry in changed.values():
                entry['status'] = 'accepted'
            try:
                self._save_ledger()
            except Exception:
                for entry in changed.values():
                    entry['status'] = 'unknown'
                raise
            # 직접 응답과 동일하게 저장이 끝난 모든 답장을 질문별로 반영한다.
            answered = False
            for key, entry in changed.items():
                answered |= self._remember_accepted_answer(key, entry)
        with session.condition:
            session.changed(watch=answered)

    def _submission_meta(self, session, view):
        self._reconcile_submissions(session)
        # 이 화면은 접수 확인 전에 만들어졌을 수 있다. 표시 중인 질문에만 적용한다.
        if view.get('requests') and session.question_skips:
            view['requests'] = session.question_skips.project(session.id, view['requests'])
        self._refresh_saved_async(session, receipts=True)
        with self.submit_lock:
            entries = [(k.split(":")[1], copy.deepcopy(v))
                       for k, v in self._account_submissions(session.id, view.get('draftAccountIdentity', ''))]
            # Native goal creates live in the goal-command ledger, while older
            # prompt-based goals remain in submissions. Merge both by request id
            # so a newly created native goal cannot be shadowed by a stale entry.
            merged = {key: value for key, value in entries}
            for key, value in self.goal_commands.items():
                if not key.startswith(session.id + ":") or value.get('action') != 'create':
                    continue
                command_id = key.split(':', 2)[-1]
                command_entry = {
                    'text': value.get('objective', ''), 'status': 'accepted', 'at': value.get('at', 0),
                    'workMode': 'goal', 'goalConfirmed': bool((value.get('response') or {}).get('confirmed')),
                    'goalCancelled': bool(value.get('goalCancelled')), 'goalSource': 'command',
                    'goalState': value.get('state'),
                }
                old = merged.get(command_id)
                if not old or command_entry['at'] >= old.get('at', 0):
                    merged[command_id] = command_entry
        activation_ids = self._goal_activation_ids(session.id)
        view["submissions"] = [{"id": k, "text": v["text"], "status": v["status"], 'version': queue_version(k, v),
                                'canSendNow': v['status'] == 'queued' and not v.get('goalActivation') and not v.get('cliRelease'),
                                **({'queueInputError': v['queueInputError']}
                                   if v['status'] == 'queued' and v.get('queueInputError') else {}),
                                **({'attachments': v['attachmentNames']} if v.get('attachmentNames') else {})}
                               for k, v in entries if v["status"] in ("queued", "unknown")
                               and k not in activation_ids]
        view["goalSubmission"] = None
        goal = view.get('goal')
        goal_commands = [(k.split(':',2)[-1], copy.deepcopy(v)) for k, v in self.goal_commands.items()
                         if k.startswith(session.id + ':') and (v.get('workMode') == 'goal' or v.get('action') == 'cancel')]
        latest_goal_command = max(goal_commands, key=lambda pair: pair[1].get('at', 0), default=None)
        if latest_goal_command and latest_goal_command[1].get('action') == 'cancel':
            return
        # The direct GoalRPC connection can leave the desktop owner's in-memory
        # thread goal behind after the owner deletes or completes it. Once
        # native storage is readable and proves absence, do not turn that stale
        # snapshot into a mobile-only "unconfirmed" dead end.
        if (latest_goal_command and latest_goal_command[1].get('action') == 'create' and
                (latest_goal_command[1].get('response') or {}).get('confirmed') and
                time.time() - latest_goal_command[1].get('confirmedAt', latest_goal_command[1].get('at', 0)) > 1 and
                self.local and native_goal_absent(self.codex_home, session.id)):
            view['goal'] = None
            return
        goals = [(k, v) for k, v in merged.items() if v.get("workMode") == "goal"]
        if not goals:
            return
        key, entry = max(goals, key=lambda pair: pair[1]["at"])
        objective = entry["text"].strip()
        goal = view.get("goal")

        # Once the authoritative native goal is cleared, hide a stale desktop
        # snapshot instead of offering a second cancel.
        if entry.get("goalCancelled"):
            return

        goal_statuses = {"active", "paused", "blocked", "usageLimited", "budgetLimited", "complete"}
        if entry.get("goalConfirmed") and (not goal or goal.get("objective", "").strip() != objective or goal.get("status") not in goal_statuses):
            # A later clear/replace happened elsewhere; expose the stale request only briefly as unconfirmed.
            view["goalSubmission"] = {"id": key, "objective": entry["text"], "status": "unconfirmed"}
            return
        if goal and goal.get("objective", "").strip() == objective and goal.get("status") in goal_statuses:
            if not entry.get("goalConfirmed") and entry.get("goalSource") != 'command':
                with self.submit_lock:
                    self.submissions[session.id + ":" + key]["goalConfirmed"] = True
                    self._save_ledger()
            return
        status = "unknown" if entry["status"] == "unknown" or entry.get("goalState") == "unknown" else "pending"
        # Legacy prompt-based requests created a real turn. Once that turn ends
        # without a native goal, the request is unconfirmed rather than blocking
        # the newer native Goal API forever.
        with session.condition:
            for turn in ordered_turns(session.state or {}):
                params = turn.get("params", {})
                if params.get("clientUserMessageId") == key and turn.get("status") in ("completed", "failed", "interrupted"):
                    status = "unconfirmed"
                    break
        view["goalSubmission"] = {"id": key, "objective": entry["text"], "status": status}

    @operation(entry_only=True)
    def workspace(self, thread_id, action, params):
        uuid.UUID(thread_id)
        # Read project metadata only: file browsing never activates a Codex owner.
        metadata = self.store.get(thread_id)
        root = metadata.get('cwd')
        history_path = metadata.get('rollout_path')
        if self.local:
            return workspace_operation(root, action, params, history_path=history_path)
        if not isinstance(self.store, RemoteStore):
            raise RemoteUnavailable('이 호스트는 현재 파일 탐색을 지원하지 않습니다.')
        source = source_text('features/workspace/workspace.py')
        if action in ('download-stream', 'archive-stream'):
            source += '\nimport json, sys\ntry:\n with operate(**' + payload({'root': root, 'action': action, 'params': params, 'history_path': history_path}) + ') as (metadata, stream):\n  sys.stdout.buffer.write(json.dumps(metadata).encode()+b"\\n")\n  while True:\n   chunk=stream.read(65536)\n   if not chunk: break\n   sys.stdout.buffer.write(chunk)\nexcept (ValueError, PermissionError, OSError) as error:\n sys.stdout.buffer.write(json.dumps({"error": str(error), "permission": isinstance(error, PermissionError)}).encode()+b"\\n")\n'
            return ssh_download(self.store.alias, source)
        source += '\nimport json\ntry:\n result={"value": operate(**' + payload({'root': root, 'action': action, 'params': params, 'history_path': history_path}) + ')}\nexcept (ValueError, PermissionError) as error:\n result={"error": str(error)}\nprint(json.dumps(result, ensure_ascii=False))\n'
        result = ssh_read(self.store.alias, source, timeout=60)
        if 'error' in result: raise ValueError(result['error'])
        return result['value']

    @contextmanager
    def _agent_connection(self, meta, *, write):
        """부모의 기존 실행 연결만 사용한다. 조회로 스레드를 시작하거나 재개하지 않는다."""
        if meta['rootOrigin'] == 'cli':
            root = meta['rootId']
            cli = self.cli_sessions
            cli._require_joined(root)
            if write:
                cli._check_joined_identity(root)
                self._verify_cli_submission_account(self.session(root, attach=False, background=True))
            with cli.lock:
                process, token = cli.joined.get(root), (cli.metadata.get(root) or {}).get('connectionToken')
            if not token or process is None:
                raise AppServerUnavailable('하위 에이전트의 원본 연결을 확인할 수 없습니다.')
            def request(method, params):
                return cli.client.request(method, params, expected_process=process)
            yield request, token
            return
        if self.host != 'local' or sys.platform not in SUPPORTED_PLATFORMS or meta['rootOrigin'] != 'desktop':
            raise AppServerUnavailable('하위 에이전트의 원본 연결을 확인할 수 없습니다.')
        from bridge.clients.codex.desktop_runtime import connect, initialization_lock
        with initialization_lock(self.codex_home):
            client = connect(self.codex_home, self.catalog_reader.executable)
            if client is None:
                raise AppServerUnavailable('하위 에이전트의 원본 연결을 확인할 수 없습니다.')
            try:
                yield client.request, client.desktop_generation
            finally:
                client.close()

    @operation
    def send_subagent(self, thread_id, agent_id, body):
        return self.agent_chats.send(thread_id, agent_id, body)

    def subagents(self, thread_id, agent_id=None, *, live=False):
        uuid.UUID(thread_id)
        if not agent_id: return self.store.subagents(thread_id)
        uuid.UUID(agent_id)
        if live and self.observation_enabled():
            try:
                return self.agent_chats.view(thread_id, agent_id)
            except (AppServerError, IPCError, OSError, ValueError):
                pass  # 저장 기록도 부모 관계를 독립적으로 확인한다.
        state = self.store.subagent_history(thread_id, agent_id)
        view = normalize_state(state, False, image_cache=TOOL_IMAGE_CACHE)
        # Saved logs are evidence of the last recorded state, not a live heartbeat.
        # Subagent screenshots have no preview route; omit their descriptors.
        return {'id': agent_id, 'title': view['title'], 'turns': SubagentChat.conversation_turns(view),
                'historyComplete': view['historyComplete'], 'saved': True}

    @operation(entry_only=True)
    def terminal(self, thread_id, owner, action, params):
        uuid.UUID(thread_id)
        if action == 'info':
            root = self.store.get(thread_id).get('cwd')
            from bridge.platforms.posix.terminal import default_shell
            return {'cwd': root, 'host': self.host, 'mode': 'pty',
                    'shell': default_shell() if self.local else None}
        identifier = params.get('id', '')
        if action == 'open':
            root = self.store.get(thread_id).get('cwd')
            return self.terminals.open_session(owner, thread_id, identifier, root, params.get('cols'), params.get('rows'),
                                                self.store.alias if isinstance(self.store, RemoteStore) else None)
        if action in ('input', 'resize', 'close', 'poll', 'complete'):
            session = self.terminals.session(owner, thread_id, identifier)
            if action == 'input': return session.write(params.get('inputId'), params.get('data'))
            if action == 'resize': return session.resize(params.get('cols'), params.get('rows'))
            if action == 'close': session.stop(); return {'closed': True}
            if action == 'complete':
                from bridge.features.terminals.completion import complete_path
                return (session.complete(params.get('text'), params.get('selectionStart'))
                        if hasattr(session, 'complete') else complete_path(session, params.get('text'), params.get('selectionStart')))
            after = params.get('after', 0)
            if type(after) is not int or not 0 <= after <= 10**12: raise ValueError('잘못된 출력 커서')
            wait_ms = params.get('waitMs', 0)
            if type(wait_ms) is not int or not 0 <= wait_ms <= 1000: raise ValueError('잘못된 대기 시간')
            return session.read(after, wait_ms)
        if action == 'start':
            root = self.store.get(thread_id).get('cwd')
            return self.terminals.start(owner, thread_id, identifier, root, params.get('command'),
                                        self.store.alias if isinstance(self.store, RemoteStore) else None)
        job = self.terminals.get(owner, thread_id, identifier)
        if action == 'stop': job.stop()
        elif action != 'read': raise ValueError('알 수 없는 터미널 작업')
        after = params.get('after', 0)
        if not isinstance(after, int) or not 0 <= after <= 10**12: raise ValueError('잘못된 출력 커서')
        return job.read(after)

    def artifact(self, thread_id, artifact_id):
        session = self.session(thread_id, attach=False)
        with session.condition:
            source = session.state if session.connected else session.history_state or session.state
            files = artifact_paths(source or {}, self.store.home) if self.local else {}
        if self.local and artifact_id not in files and ('file', artifact_id) in session.history_links:
            return self._history_resource(session, 'file', artifact_id)
        if artifact_id not in files:
            raise KeyError("파일이 이 채팅의 작업 디렉터리에 속하지 않습니다.")
        return files[artifact_id]

    @operation(entry_only=True)
    def visualization(self, thread_id, identifier):
        session = self.session(thread_id, attach=False)
        with session.condition:
            view = session.view()
            paths = visualization_paths(
                message.get('text', '')
                for turn in view['turns'] for message in turn['messages'] if message['role'] == 'assistant'
            )
            cwd = view.get('cwd')
        path = next((path for path in paths if visualization_id(path) == identifier), None)
        if path is None and self.local and ('visualization', identifier) in session.history_links:
            try:
                return self._history_resource(session, 'visualization', identifier)
            except KeyError:
                pass
        if path is None:
            raise PermissionError("이 시각화는 이 채팅에서 참조되지 않습니다.")
        if self.local:
            return read_visualization(path, cwd, self.store.home)
        if not isinstance(self.store, RemoteStore):
            raise RemoteUnavailable('이 호스트는 일시적으로 시각화 파일을 읽을 수 없습니다.')
        result = ssh_read(self.store.alias, visualization_read_request(path, cwd), timeout=60)
        if 'error' in result:
            raise ValueError(result['error'])
        return result['value']

    def _annotate_upload_attachments(self, session, rows):
        """Add preview ids only for images recorded in this chat's upload ledger."""
        paths = {a['path'] for row in rows for a in row.get('attachments', [])
                 if a.get('type') in ('localImage', 'image') and isinstance(a.get('path'), str)}
        if not paths:
            return
        by_path = self.uploads.by_path(session.id, paths)
        for row in rows:
            for attachment in row.get('attachments', []):
                path = attachment.get('path')
                if attachment.get('type') not in ('localImage', 'image') or not isinstance(path, str):
                    continue
                resolved = str(Path(path).resolve())
                upload = by_path.get(resolved)
                if upload and upload.get('image'):
                    attachment['uploadId'] = upload['id']
                    attachment['mime'] = upload['image']
                    attachment['thumb'] = upload.get('thumb')
                    attachment['name'] = upload.get('name') or attachment.get('name')
                elif self.local:
                    attachment['desktopId'] = hashlib.sha256(resolved.encode('utf-8')).hexdigest()
                if not attachment.get('name'):
                    attachment['name'] = Path(path).name
                # Preview metadata is enough for the browser. The private upload
                # path must never cross the authenticated web API boundary.
                attachment.pop('path', None)

    @staticmethod
    def _native_user_image_paths(turns):
        for turn in turns:
            for item in items_array(turn.get('items', [])):
                if item.get('type') not in ('userMessage', 'steeringUserMessage'):
                    continue
                content = item.get('content') or item.get('input') or []
                if isinstance(content, list):
                    for attachment in content:
                        if isinstance(attachment, dict) and attachment.get('type') == 'localImage':
                            path = attachment.get('path')
                            if isinstance(path, str) and path:
                                yield Path(path)

    @staticmethod
    def _projected_user_image_paths(turns):
        paths = set()
        for turn in turns:
            for row in turn['messages']:
                if row.get('kind') not in ('userMessage', 'steeringUserMessage') or row.get('_syntheticId'):
                    continue
                for attachment in row.get('attachments', ()):
                    path = attachment.get('path')
                    if (attachment.get('type') == 'localImage' and isinstance(path, str)
                            and '\x00' not in path and not path.startswith(('//', '\\\\')) and Path(path).is_absolute()):
                        paths.add(Path(path))
        return frozenset(paths)

    def desktop_image_preview(self, thread_id, image_id):
        """Serve an image evidenced by this thread, without activating its owner."""
        if not re.fullmatch(r'[0-9a-f]{64}', image_id):
            raise ValueError('데스크톱 사진 ID가 잘못되었습니다.')
        session = self.session(thread_id, attach=False)
        attachment = session.tool_image(image_id)
        if attachment is not None:
            raw = session.tool_image_cache.preview(attachment)
            # A patch may have removed/replaced the image while decoding outside
            # the session lock. Cached bytes alone never authorize a preview.
            if raw is not None and session.tool_image(image_id) == attachment:
                return {'previewBytes': raw, 'previewMime': attachment['mime'],
                        'previewSha256': image_id, 'name': attachment['name']}, 'tool'
        if self.local and ('tool', image_id) in session.history_links:
            return self._history_resource(session, 'tool', image_id), 'tool'
        paths = []
        with session.condition:
            source = (session.state if session.connected else session.history_state or session.state) or {}
            paths.extend(self._native_user_image_paths(ordered_turns(source)))
            paths.extend(referenced_model_images(source, image_views_only=True))
        for path in paths:
            try:
                resolved = path.resolve()
                if hashlib.sha256(str(resolved).encode('utf-8')).hexdigest() != image_id or not resolved.is_file():
                    continue
                data = resolved.read_bytes()
            except OSError:
                continue
            mime = image_type(data)
            if not mime:
                continue
            return {'previewPath': str(resolved), 'previewMime': mime,
                    'previewSha256': hashlib.sha256(data).hexdigest(),
                    'name': resolved.name}, 'desktop'
        if self.local:
            preview = self._saved_desktop_image_preview(session, image_id)
            if preview is None and ('image', image_id) in session.history_links:
                preview = self._history_resource(session, 'image', image_id)
            if preview is not None:
                return preview, 'desktop'
        raise KeyError('데스크톱 이미지가 존재하지 않거나 더 이상 사용할 수 없습니다.')

    def _saved_desktop_image_preview(self, session, image_id):
        """실제 화면에 합쳐진 저장 기록의 런타임 이미지 참조만 다시 확인한다."""
        with session.condition:
            if not session.connected:
                return None
            native, saved = session.state, session.history_state
            revision, sequence, owner = session.sync_history_revision, session.sequence, session.owner
            desktop_history = session.origin in ('cli', 'ide') and session.runtime == 'desktop'
            tail = session.desktop_saved_image_evidence
            epoch = session.connection_epoch
            if session.runtime != 'desktop' or not tail or tail[0] != (owner, epoch, session.watch_revision, revision):
                tail = None
            saved_view = session.saved_view
        source = native or {}
        if (not saved or revision is None or saved.get('id', saved.get('sessionId')) != session.id
                or source.get('id', source.get('sessionId', session.id)) != session.id):
            return None
        history = source.get('turnHistory', {}).get('history', {})
        complete = history.get('isComplete', source.get('turnsPagination', {}).get('hasLoadedOldest', True))
        if complete and not desktop_history and not tail:
            return None
        native_turns, saved_turns = ordered_turns(source), ordered_turns(saved)
        first = native_turns[0].get('turnId') if native_turns else None
        end = (next((i for i, turn in enumerate(saved_turns) if first and turn.get('turnId') == first), 0)
               if native_turns else len(saved_turns))
        visible = saved_turns[:end] if not complete or desktop_history else []
        # 사용자 사진은 화면에 표시한 행과 저장된 네이티브 입력이 모두 있어야 한다.
        user_paths = tail[2] if tail else frozenset()
        if visible and saved_view:
            prefix = {turn.get('turnId') for turn in visible}
            user_paths |= self._projected_user_image_paths(turn for turn in saved_view['turns'] if turn['id'] in prefix)
        if tail and tail[1]:
            live = {turn.get('turnId') for turn in native_turns}
            visible.extend(turn for turn in saved_turns if turn.get('turnId') in tail[1] and turn.get('turnId') not in live)
        paths = referenced_model_images({'turns': visible}, image_views_only=True)
        if user_paths:
            paths.update(path for path in self._native_user_image_paths(saved_turns) if path in user_paths)

        preview = self._read_saved_image(session, image_id, paths, revision)
        with session.condition:
            if (session.connected and session.sequence == sequence and session.owner == owner
                    and session.connection_epoch == epoch and (not tail or session.desktop_saved_image_evidence == tail)
                    and session.state is native and session.history_state is saved and session.sync_history_revision == revision):
                return preview
        return None

    def _read_saved_image(self, session, image_id, paths, revision):
        for path in paths:
            try:
                resolved = path.resolve()
                if hashlib.sha256(str(resolved).encode('utf-8')).hexdigest() != image_id or not resolved.is_file():
                    continue
                # 파일 경로 접근에는 기존 기록이 그대로인지 확인해야 한다.
                if self.store.history_revision(session.id) != revision:
                    return None
                # 이후 원본을 다시 열지 않도록 검증한 바이트만 응답한다.
                data = resolved.read_bytes()
                if path.resolve() != resolved or self.store.history_revision(session.id) != revision:
                    return None
            except (KeyError, ValueError, OSError, StoreUnavailable):
                return None
            mime = image_type(data)
            if mime:
                return {'previewBytes': data, 'previewMime': mime,
                        'previewSha256': hashlib.sha256(data).hexdigest(), 'name': resolved.name}
        return None

    def _merge_submission_attachments(self, session, rows):
        """Show every submitted attachment, including files passed only as context."""
        with self.submit_lock:
            submissions = {key.rsplit(':', 1)[-1]: copy.deepcopy(value) for key, value in self.submissions.items()
                           if key.startswith(session.id + ':') and value.get('attachmentNames')}
        for row in rows:
            request_id = row.get('requestId')
            if not request_id:
                continue
            names = []
            entry = submissions.get(request_id)
            if not entry:
                continue
            for name in entry.get('attachmentNames') or []:
                if name not in names:
                    names.append(name)
            if row.get('role') != 'user' or not names:
                continue
            attachments = row.setdefault('attachments', [])
            existing = {item.get('name') for item in attachments}
            for name in names:
                if name not in existing:
                    attachments.append({'type': 'file', 'name': name})

    def _overlay_native_goal(self, session, thread_id, view):
        if not self.local or session.runtime == "cli":
            return view
        native_goal = normalize_goal(read_native_goal(self.codex_home, thread_id))
        if native_goal:
            view["goal"] = native_goal
        elif native_goal_absent(self.codex_home, thread_id):
            view["goal"] = None
        elif view.get("goal") and self._cancelled_goal_objective(thread_id, view["goal"].get("objective", "")):
            view["goal"] = None
        return view

    def sync_watch_source(self, thread_id):
        session = self.session(thread_id, background=True, attach=False)

        def probe():
            try:
                revision = self.store.history_revision(thread_id)
            except (OSError, RemoteUnavailable, StoreUnavailable):
                revision = None
            self._check_desktop_snapshot(session, revision)
            return session.sequence, revision, self._goal_data_revision()

        def wait(previous, delay):
            with session.condition:
                session.condition.wait_for(lambda: session.sequence != previous[0], timeout=delay)

        return probe, wait, .2 if self.local else 2

    def _recent_revision(self, session):
        with session.condition:
            live_usage = context_usage(session.state or {})
            needs_usage = session.connected and (live_usage is None or live_usage['cached'])
            since = session.context_usage_revision
        if not needs_usage:
            return self.store.history_revision(session.id)
        # Read the saved counter in the same request as the rollout revision.
        # A complete owner timeline need not import message bodies to show it.
        status = self.store.history_status(session.id, include_usage=True, known_revision=since)
        usage = context_usage({'latestTokenUsageInfo': status.get('tokenUsage'), 'tokenUsageFromHistory': True})
        with session.condition:
            session.context_usage_revision = status['revision']
            if usage is not None and session.recorded_context_usage != usage:
                session.recorded_context_usage = usage
                session.changed()
        return status['revision']

    @staticmethod
    def _desktop_snapshot_behind(state, activity):
        """확인된 최신 턴의 시작·완료·메시지 사건으로 원본 지연을 판단한다."""
        turns = ordered_turns(state or {})
        latest = turns[-1] if turns else {}
        current = latest.get('turnId')
        recorded_turn = next(reversed(activity), None)
        if recorded_turn is not None and all(turn.get('turnId') != recorded_turn for turn in turns):
            recorded = activity[recorded_turn]
            # Only an ordered start after a known turn supports ongoing retries.
            kind = 'new-turn' if recorded.get('started') and (not turns or current in activity) else 'unanchored'
            return (kind, recorded_turn, recorded.get('status'), recorded.get('message'))
        event = activity.get(current, {})
        if event.get('status') and latest.get('status') == 'inProgress':
            return (event['status'], current)
        missing = Bridge._missing_desktop_message_ids(latest, event)
        return ('message', current, missing[0]) if missing else None

    @staticmethod
    def _missing_desktop_message_ids(turn, event, displayed=()):
        ids = dict(event.get('userMessages', {}))
        if message := event.get('message'):
            ids.setdefault(message, None)
        if not ids:
            return ()
        items = turn.get('items', [])
        partial = (turn.get('_itemsComplete') is False
                   or (turn.get('itemsPagination') or {}).get('hasLoadedOldest') is False
                   or isinstance(items, dict) and items.get('isComplete') is False)
        if partial:
            return ()
        items = items_array(items)
        known = {item.get('id') for item in items} | {row.get('id') for row in displayed}
        requests = {request_id(item) for item in items if item.get('type') in ('userMessage', 'steeringUserMessage')}
        requests.update(row.get('requestId') for row in displayed if row.get('role') == 'user')
        return tuple(identifier for identifier, alias in ids.items()
                     if identifier not in known and (not alias or alias not in requests))

    def _check_desktop_snapshot(self, session, revision):
        """읽기 응답을 막지 않고 같은 채팅의 원래 소유자에게만 스냅샷을 다시 요청한다."""
        if not self.local or not revision or len(revision) != 5 or type(revision[0]) is not int:
            return
        with session.condition:
            scope = (session.owner, session.connection_epoch)
            key = (scope, revision)
            now = time.monotonic()
            scan = session.desktop_snapshot_scan
            retry = session.desktop_snapshot_retry
            if (not self._desktop_snapshot_current(session, scope) or session.desktop_snapshot_pending
                    or session.desktop_snapshot_check == key
                    or scan and scan[0] == scope and scan[1] > now - DESKTOP_SNAPSHOT_SCAN_INTERVAL
                    or retry and retry[0] == key and retry[1] > now):
                return
            if self.ipc.is_shared_owner(scope[0]) and not self.ipc.hosted_snapshot_refresh:
                return
            session.desktop_snapshot_check = key
            session.desktop_snapshot_scan = (scope, now)
            session.desktop_snapshot_retry = None
            session.desktop_snapshot_pending = True

        def recover():
            retry_delay = None
            try:
                activity = self.store.live_rollout_activity(session.id, revision)
                if activity is None:
                    retry_delay = 2
                    return
                with session.condition:
                    missing = self._desktop_snapshot_behind(session.state, activity)
                    previous = session.desktop_snapshot_attempt
                    if not missing:
                        return
                    uncertain = missing[0] == 'unanchored'
                    max_attempts = 1 if uncertain and not self.ipc.is_shared_owner(scope[0]) else 2
                    attempts = 0
                    if previous and previous[0] == scope:
                        same = previous[1] == missing
                        if same and uncertain:
                            attempts = previous[3]
                            if attempts >= max_attempts:
                                return
                        # 같은 누락은 저속으로 재확인하고 인접한 새 사건도 한꺼번에 요청하지 않는다.
                        delay = previous[2] + (15 if same and not uncertain else 1) - time.monotonic()
                        if delay > 0:
                            retry_delay = delay
                            return
                for _ in range(max_attempts - attempts):
                    with session.condition:
                        if not self._desktop_snapshot_current(session, scope):
                            return
                        current = self._desktop_snapshot_behind(session.state, activity)
                        if current != missing:
                            retry_delay = 1 if current else None
                            return
                    if not self._request_desktop_snapshot(session.id, scope[0]):
                        retry_delay = 2
                        return
                    with session.condition:
                        attempts += 1
                        session.desktop_snapshot_attempt = (scope, missing, time.monotonic(), attempts)
                        if session.condition.wait_for(lambda: not self._desktop_snapshot_current(session, scope)
                                or self._desktop_snapshot_behind(session.state, activity) != missing, timeout=1):
                            if self._desktop_snapshot_current(session, scope) and self._desktop_snapshot_behind(session.state, activity):
                                retry_delay = 1
                            return
                # 자동 시도에 응답이 없으면 이후 감시에서 저속으로 다시 확인할 수 있다.
                if not uncertain:
                    retry_delay = 15
            except (OSError, KeyError, ValueError, StoreUnavailable, IPCError):
                retry_delay = 2
                logging.getLogger(__name__).debug('Could not recheck original Codex desktop snapshot')
            finally:
                with session.condition:
                    if retry_delay is not None:
                        session.desktop_snapshot_check = None
                        session.desktop_snapshot_retry = (key, time.monotonic() + retry_delay)
                    session.desktop_snapshot_pending = False
                    session.condition.notify_all()

        threading.Thread(target=recover, daemon=True, name='desktop-snapshot-recheck').start()

    def _request_desktop_snapshot(self, thread_id, owner):
        if self.ipc.is_shared_owner(owner):
            # Refresh the existing shared subscription. Re-following can drop it on a read failure.
            if not self.ipc.hosted_snapshot_refresh:
                return False
            response = self.ipc.request('thread-follower-refresh-snapshot', {'conversationId': thread_id},
                                        target=owner, host=self.native_host, timeout=2, deadline=time.monotonic() + 2)
            return response['result']['queued'] is True
        else:
            self.ipc.follow(thread_id, owner, host=self.native_host)
        return True

    def _desktop_snapshot_current(self, session, scope):
        return (session.connected and session.runtime == 'desktop' and scope[0]
                and (session.owner, session.connection_epoch) == scope
                and not session.desktop_stream_error and not self.closed.is_set() and self.observation_enabled())

    @staticmethod
    def _native_history_complete(native):
        # 전체 투영을 만들기 전에 네이티브 원본의 페이지 경계를 확인한다.
        history = native.get('turnHistory', {}).get('history', {})
        complete = history.get('isComplete', native.get('turnsPagination', {}).get('hasLoadedOldest', True))
        return complete and all(Bridge._native_turn_items_complete(turn) for turn in ordered_turns(native))

    @staticmethod
    def _native_turn_items_complete(turn):
        items = turn.get('items')
        return (turn.get('_itemsComplete') is not False
                and (turn.get('itemsPagination') or {}).get('hasLoadedOldest') is not False
                and (not isinstance(items, dict) or items.get('isComplete') is not False))

    def _saved_tail_activity(self, session, native, revision, *, probe):
        """짧은 저장 기록의 끝을 확인하고 최신 원본에 빠진 사건만 찾는다."""
        if not revision or len(revision) != 5 or type(revision[0]) is not int:
            return {}
        with session.condition:
            key = (session.owner, session.connection_epoch, tuple(revision))
            current = session.desktop_saved_tail_probe
            if current and current[0] == key:
                return current[1]
        if not probe:
            return {}
        try:
            activity = self.store.live_rollout_activity(session.id, revision)
        except (OSError, StoreUnavailable):
            return None
        if activity is None:
            return None
        with session.condition:
            if session.state is not native or (session.owner, session.connection_epoch) != key[:2]:
                return None
            missing = activity if self._desktop_snapshot_behind(native or {}, activity) else {}
            session.desktop_saved_tail_probe = (key, missing)
            return missing

    def _project_saved_tail(self, session, view, native, saved, image_turns):
        """확정된 저장 메시지를 표시용으로만 합치고 실시간 상태는 유지한다."""
        if not saved or saved.get('id') != session.id or native.get('id') != session.id:
            return view
        native_turns = ordered_turns(native)
        saved_turns = ordered_turns(saved)
        if not saved_turns:
            return view
        anchor = native_turns[-1].get('turnId') if native_turns else None
        separated = False
        if native_turns:
            start = next((i for i, turn in enumerate(saved_turns) if anchor and turn.get('turnId') == anchor), None)
            if start is None:
                # 긴 새 턴은 항목을 제한한 창에서 기준 턴을 밀어낼 수 있다.
                # 저장 시각으로 새 창임을 확인한 경우 중간 범위를 건너붙이지 않는다.
                live_time = native_turns[-1].get('turnStartedAtMs')
                saved_time = saved_turns[0].get('turnStartedAtMs')
                if not (type(live_time) is int and type(saved_time) is int and 0 < live_time < saved_time):
                    return view
                start, separated = 0, True
        else:
            start = 0
        visible = {turn['id']: turn for turn in view['turns']}
        live = visible.get(anchor)
        terminal = ('completed', 'interrupted', 'failed', 'cancelled', 'aborted')
        candidates = []
        for turn in saved_turns[start:]:
            identifier = turn.get('turnId')
            if not identifier or (identifier in visible and identifier != anchor):
                continue
            if identifier == anchor or turn.get('status') in terminal:
                # 같은 턴의 저장 활동도 삽입 위치를 검증하는 기준으로 사용한다.
                candidates.append(turn)
            else:
                items = [item for item in items_array(turn.get('items'))
                         if item.get('type') in ('userMessage', 'steeringUserMessage') and item.get('id')]
                if items:
                    # 발송 기록은 표시하되 저장본으로 실행 상태를 추정하지 않는다.
                    candidates.append({**turn, 'items': items, 'status': None, '_itemsComplete': False})
        if not candidates:
            return view

        projected = normalize_state({'id': session.id, 'turns': candidates}, False,
                                    image_cache=session.tool_image_cache, process_bodies=False)['turns']
        added = []
        turns = list(view['turns'])
        for turn in projected:
            if turn['id'] != anchor:
                if turn['messages']:
                    added.append({**turn, 'actionable': False})
                    # 실행 중인 턴은 사용자 입력만 병합한다. 이미지 권한을 함께 부여하지 않는다.
                    if turn.get('status') in terminal:
                        image_turns.add(turn['id'])
                continue
            if not live or not turns or turns[-1] is not live:
                continue
            # 비동기 질문도 final_answer로 온다. 동일한 질문들 뒤에 저장된 마지막 답변만
            # 추가한다. 교체된 답변이나 다른 턴의 질문을 기준점으로 쓰지 않는다.
            replies = [m.get('id') for m in live['messages']
                       if m.get('role') == 'assistant' and m.get('phase') != 'commentary']
            fill_answer = not replies
            if replies and turn.get('status') == 'completed':
                questions = {item['id'] for item in items_array(native_turns[-1].get('items'))
                             if item.get('type') == 'agentMessage' and item.get('id')
                             and (item.get('questions') or item.get('_historicalQuestion') is True)}
                recorded = [m for m in turn['messages']
                            if m.get('role') == 'assistant' and m.get('phase') != 'commentary']
                fill_answer = (all(key in questions for key in replies) and len(recorded) == len(replies) + 1
                               and [m.get('id') for m in recorded[:-1]] == replies
                               and recorded[-1].get('phase') == 'final_answer')
            messages = merge_saved_turn_messages(live['messages'], turn,
                                                include_answer=fill_answer and turn.get('status') in terminal)
            if messages is not live['messages']:
                turns[-1] = {**live, 'messages': messages, 'actionable': False}
        if separated and added:
            return {**view, 'turns': added, 'historyComplete': False, 'historyWindowMore': True}
        return {**view, 'turns': turns + added}

    def _detached_history_view(self, session, saved, *, recent, located_turn=None):
        # 게시에서 밀린 조회도 현재 롤아웃의 확인된 접두 구간이면 사용할 수
        # 있다. 독립 투영은 이 요청에만 쓰고 세션의 원본과 주소 인덱스는 건드리지 않는다.
        revision = saved.get('_historyRevision')
        if revision is None or saved.get('id') != session.id:
            return None
        try:
            current = self.store.history_revision(session.id)
        except (OSError, RemoteUnavailable, StoreUnavailable):
            return None
        if not _same_rollout_history(revision, current):
            return None
        with session.condition:
            snapshot = copy.copy(session)
            if recent:
                snapshot.access = self._access(snapshot.origin, snapshot)
        scope = self._range_scope(snapshot)
        # The displayed interval already proved that this completed turn
        # preceded the loaded native tail. A one-turn lookup cannot include
        # that tail's first turn. Never substitute for an existing native turn.
        if located_turn and self._outside_loaded_tail(snapshot, located_turn):
            snapshot.connected = False
        snapshot.condition = threading.Condition()
        snapshot.recent_source = None
        snapshot.history_links = {}
        snapshot.tool_images = {}
        snapshot.tool_images_sequence = -1
        snapshot.set_history(saved)
        if recent:
            view = snapshot.recent_view()
            observation = snapshot.watch_state()
        else:
            view = snapshot._project_view(item_limit=None, process_bodies=False, include_file_diffs=True,
                                          sync_history=True)
            observation = None
        evidence = SimpleNamespace(scope=scope, images=snapshot.tool_images,
                                   indexed=saved.get('historyReadSource') == 'native-index')
        if located_turn:
            evidence.located_turns = tuple(turn['turnId'] for turn in ordered_turns(saved))
        return view, snapshot.saved_view['historyComplete'], observation, evidence

    @staticmethod
    def _outside_loaded_tail(session, turn_id):
        if not session.connected:
            return True
        native = session.state or {}
        if native.get('id', native.get('sessionId')) != session.id:
            return False
        history = native.get('turnHistory', {}).get('history', {})
        if history.get('isComplete', native.get('turnsPagination', {}).get('hasLoadedOldest', True)):
            return False
        return all(turn.get('turnId', turn.get('id')) != turn_id for turn in ordered_turns(native))

    @staticmethod
    def _recent_process_owner(session):
        if not session.connected or session.runtime != 'desktop' or not session.owner:
            return None
        return session.owner, session.connection_epoch

    def _live_window(self, session):
        # 호출자가 condition을 보유한다. 길이와 키는 조회 순서에만 쓰며
        # 실제 행, 버전, 페이지 경계는 항상 원본에서 다시 검증한다.
        hint = session.sync_live_window
        owner = self._recent_process_owner(session)
        if hint and owner:
            current = next(reversed(ordered_turns(session.state or {})), {})
            if current.get('status') == 'inProgress' and hint.scope == (*owner, current.get('turnId')):
                return hint
        return None

    def _recent_process_evidence(self, session, key, revision):
        with self._history_slot(session.recent_lock, None), session.condition:
            projection = session.sync_timeline
            group = projection.process_groups.get(key)
            source = projection.meta.get('syncProcessSource')
            owner = self._recent_process_owner(session)
            if (group and source and owner and source[0] == owner and _same_rollout_history(source[1], revision)
                    and group[0]['turnId'] in projection.meta.get('syncPartialTurns', ())):
                return SimpleNamespace(scope=(*owner, group[0]['turnId']), revision=source[1],
                                       children=tuple(row['key'] for row in group))
        return None

    @staticmethod
    def _replacement_process_groups(projection, key, turn_id, children):
        if key in projection.process_groups:
            return ()
        wanted = set(children)
        matches = tuple(row['key'] for row in projection.rows if row['key'] in wanted)
        if matches != children:
            return ()
        replacements = {}
        for replacement, group in projection.process_groups.items():
            if group[0]['turnId'] == turn_id:
                for row in group:
                    if row['key'] in wanted:
                        replacements[row['key']] = replacement
        return tuple(dict.fromkeys(replacements[child] for child in children)) if wanted == replacements.keys() else ()

    def _missing_saved_messages(self, native, activity, view):
        if not activity or not (missing := self._desktop_snapshot_behind(native or {}, activity)):
            return False
        identifier = missing[1]
        turn = next((turn for turn in view['turns'] if turn['id'] == identifier), None)
        original = next((turn for turn in ordered_turns(native or {}) if turn.get('turnId') == identifier), {})
        return not turn or bool(self._missing_desktop_message_ids(original, activity.get(identifier, {}), turn['messages']))

    def _sync_history_source(self, session, mode, options):
        # 읽은 저장본과 그 저장본으로 만든 화면을 함께 반환한다. 다른 조회가
        # 공용 저장본을 교체해도 이미 확인한 행과 버전은 그대로 응답에 사용한다.
        local_recent = self.local and mode == 'recent'
        with session.condition:
            refresh = not session.connected and (not session.history_state or mode in ('watch', 'recent'))
            local_desktop = self.local and session.connected and session.runtime == 'desktop'
            if local_recent:
                # The native index pages by item. If it falls behind, the raw
                # rollout reader pages by turn and ignores the item limit.
                # 첫 화면을 채우느라 확장한 과거 기록을 가이드 한 건마다 다시 읽지 않는다.
                # 확인된 입력을 못 찾으면 아래에서 기존 페이지 경계까지 확장한다.
                anchor = options.get('liveInput')
                live_owner = self._recent_process_owner(session) if local_desktop else None
                incremental = live_owner and anchor in (options.get('known') or {}) and not options.get('omitTurn')
                saved_limit, item_limit = 2, RECENT_INITIAL_ITEMS if incremental else session.sync_recent_item_limit
                if incremental:
                    current = next(reversed(ordered_turns(session.state or {})), {})
                    hint = self._live_window(session)
                    # 과거 조회가 저장본을 교체해도 같은 연결·턴에서 확인한 길이만 재사용한다.
                    if hint and not self._native_turn_items_complete(current):
                        item_limit = max(item_limit, hint.size + RECENT_PROCESS_APPEND_ROWS)
            else:
                # 한 번의 깊은 탐색이 다른 묶음이나 본문 조회의 시작 크기가 되지 않게 한다.
                history_target = (mode, options.get('key'), options.get('start'), options.get('end'),
                                  options.get('before') if mode == 'older' else None)
                saved_limit, item_limit = 2, RECENT_INITIAL_ITEMS
                if session.sync_history_target in (None, history_target):
                    saved_limit = max(session.history_limit, session.sync_history_turn_limit)
                    item_limit = max(session.timeline_limit, session.sync_history_item_limit)
                hint = self._live_window(session) if local_desktop and mode == 'process' else None
                if hint and options['key'] in hint.groups:
                    saved_limit, item_limit = 2, max(RECENT_INITIAL_ITEMS, hint.size + RECENT_PROCESS_APPEND_ROWS)
            revision = session.sync_history_revision
        unavailable = False
        process_candidate = None
        process_window = None
        if mode in ('watch', 'recent') or refresh or local_desktop:
            try:
                revision = self._recent_revision(session) if mode == 'recent' else self.store.history_revision(session.id)
            except FileNotFoundError:
                # A newly opened native session can be visible to its owner
                # before its first rollout file is present.
                unavailable = refresh and not session.history_state
            except (OSError, RemoteUnavailable, StoreUnavailable):
                if refresh and not session.history_state and mode != 'watch':
                    raise
                unavailable = local_desktop
            if mode in ('watch', 'recent'):
                self._check_desktop_snapshot(session, revision)
            with session.condition:
                pending_index = ((session.history_state or {}).get('_pendingIndex')
                                 if self.local and mode in ('watch', 'recent') and revision
                                 and revision == session.sync_history_revision else None)
                refresh = refresh and (session.history_state is None or session.sync_history_revision != revision)
                check_live = mode != 'watch' and session.connected and session.sync_history_revision != revision
                window = session.sync_recent_process_window
                if (window and window.scope[:2] == self._recent_process_owner(session)
                        and _same_rollout_history(window.revision, revision)):
                    if local_recent:
                        native_turn = next(reversed(ordered_turns(session.state or {})), {})
                        if native_turn.get('turnId') == window.scope[-1] and not self._native_turn_items_complete(native_turn):
                            process_window = window
                            padding = RECENT_PROCESS_APPEND_ROWS if revision != window.revision else 0
                            item_limit = max(item_limit, window.limit + padding)
                    elif (mode == 'process' and options['key'] == window.key and revision == window.revision
                          and session.revision == window.native_revision):
                        raise history_sync.SyncCursorChanged('The process group has moved')
            if pending_index and self.store.history_index_ready(pending_index, revision):
                if mode == 'watch':
                    # Signal the transition without claiming to have read it.
                    return ['index-ready', revision], None, None, None
                refresh = True
            if mode == 'process' and local_desktop:
                process_candidate = self._recent_process_evidence(session, options['key'], revision)
            if check_live and mode != 'recent':
                live = session.timeline_view(True)
                refresh = not live.get('historyComplete') or any(
                    turn.get('itemsComplete') is False for turn in live.get('turns', ()))
        if mode == 'watch':
            return revision, None, None, None
        expanding = False
        detached_floor = None
        seek = None
        locate_interval = False
        races = 0
        while True:
            with session.condition:
                expected = session.history_state
                saved_revision = session.sync_history_revision
                connected, native = session.connected, session.state
            candidate = expected
            activity = (self._saved_tail_activity(session, native, revision, probe=mode == 'recent')
                        if local_desktop and connected and not unavailable else {})
            unread_revision = saved_revision
            if mode == 'recent' and saved_revision != revision:
                refresh = refresh or not (connected and self._native_history_complete(native or {}))
                if local_desktop and connected and not refresh and not unavailable:
                    refresh = activity is None or bool(activity)
            adopted = True
            unchanged = False
            if refresh and not unavailable:
                if locate_interval:
                    locate_interval = False
                    located = self._located_interval(session, options)
                    if located is not None:
                        return located
                if (local_recent and not expanding and not incremental and process_window is None
                        and item_limit > 140 and (expected or {}).get('historyReadSource') == 'native-index'):
                    # An older tool-heavy turn may no longer be on the screen.
                    # Start a fresh bounded cursor, without carrying its size forward.
                    item_limit = RECENT_INITIAL_ITEMS
                    seek = history_sync.RecentAnchor()
                elif (local_recent and not expanding and (expected or {}).get('historyReadSource') == 'native-index'
                      and saved_revision != revision and _same_rollout_history(saved_revision, revision)):
                    # Keep the current small/live bound but apply the same
                    # append and delayed-commit rules as on a long timeline.
                    seek = history_sync.RecentAnchor(max_rows=item_limit)
                elif local_recent and seek and item_limit > seek.max_rows:
                    seek = history_sync.RecentAnchor(max_rows=item_limit)
                try:
                    saved = self.store.history(session.id, turn_limit=saved_limit, item_limit=item_limit,
                                               **({'seek': seek} if seek else {}))
                except HistoryIndexPending as pending:
                    if (not local_recent or not expected or saved_revision == pending.revision
                            or not _same_rollout_history(saved_revision, pending.revision)):
                        raise history_sync.HistoryReadBusy() from pending
                    # Keep the last positive projection and its version. Watch
                    # still sees the append and requests the next snapshot.
                    unavailable, activity = True, {}
                except (FileNotFoundError, RemoteUnavailable, StoreUnavailable):
                    if not session.connected:
                        raise
                    unavailable = True
                else:
                    # 레코드 읽기 전 파일 상태와 실제로 파싱된 데이터가 다를 수 있다.
                    candidate = saved
                    saved_revision = saved.get('_historyRevision', revision)
                    unchanged = expected == saved
                    if seek and local_recent and saved.get('historyReadSource') == 'native-index':
                        item_limit = max(item_limit, sum(len(items_array(t.get('items'))) for t in ordered_turns(saved)))

                    def adopt_limits(_):
                        if session.history_state is not expected:
                            return False
                        if local_recent:
                            if saved.get('historyReadSource') in ('native-index', 'native-index-retained'):
                                if process_window is None:
                                    session.sync_recent_item_limit = item_limit
                                elif (session.sync_recent_process_window is process_window
                                      and process_window.scope[:2] == self._recent_process_owner(session)
                                      and _same_rollout_history(process_window.revision, saved_revision)):
                                    turn = next(reversed(ordered_turns(saved)), {})
                                    if turn.get('turnId') == process_window.scope[-1] and self._native_turn_items_complete(turn):
                                        items = items_array(turn.get('items'))
                                        if items:
                                            window = copy.copy(process_window)
                                            window.limit, window.tail = len(items), items[-1].get('id')
                                            session.sync_recent_process_window = window
                        else:
                            session.sync_history_target = history_target
                            session.sync_history_turn_limit = saved_limit
                            session.sync_history_item_limit = item_limit
                        return True

                    if isinstance(seek, history_sync.RangeAnchor) and saved.get('historyReadSource') == 'native-index':
                        # 긴 대조용 창은 요청 안에서만 사용한다. 최신 화면과 전송 상태가
                        # 읽는 저장본을 교체하거나 조회 종료 후 전체 명령 원본을 붙들지 않는다.
                        adopted = False
                    elif unchanged:
                        with session.condition:
                            adopted = adopt_limits(None)
                            if adopted:
                                session.sync_history_revision = saved_revision
                    else:
                        adopted = session.set_history(saved, accept=adopt_limits, revision=saved_revision)
                        if adopted:
                            expected = saved
                    if (local_desktop and connected and saved_revision != revision
                            and ((adopted and mode == 'recent') or (activity and isinstance(seek, history_sync.RangeAnchor)))):
                        # 파일이 자라는 동안 읽은 경우 실제로 읽은 개정판의 근거를 확인한다.
                        revision = saved_revision
                        activity = self._saved_tail_activity(session, native, revision, probe=True)
            index_lock = session.recent_lock if mode == 'recent' else session.timeline_lock
            with self._history_slot(index_lock, None) if self.local else index_lock:
                with session.condition:
                    adopted = adopted and session.history_state is expected and session.sync_history_revision == saved_revision
                    if adopted and mode == 'recent':
                        session.access = self._access(session.origin, session)
                        observation = session.watch_state()
                    else:
                        observation = None
                if adopted:
                    view = session.recent_view() if mode == 'recent' else session.timeline_view(True, sync_history=True)
                    use_saved_tail = bool(activity and not unavailable and saved_revision == revision)
                    if use_saved_tail:
                        image_turns = set()
                        view = self._project_saved_tail(session, view, native or {}, expected, image_turns)
                        user_image_paths = self._projected_user_image_paths(view['turns'])
                        try:
                            current_revision = self.store.history_revision(session.id)
                        except (OSError, StoreUnavailable):
                            current_revision = None
                    with session.condition:
                        adopted = session.history_state is expected and session.sync_history_revision == saved_revision
                        saved_complete = session.saved_view and session.saved_view['historyComplete']
                        still_connected, current_native = session.connected, session.state
                        if use_saved_tail:
                            adopted = (adopted and still_connected and session.runtime == 'desktop'
                                       and current_native is native and _same_rollout_history(saved_revision, current_revision))
                            if adopted:
                                scope = (session.owner, session.connection_epoch, session.watch_revision, saved_revision)
                                session.desktop_saved_image_evidence = (scope, frozenset(image_turns), user_image_paths)
                    if adopted and mode == 'recent' and not refresh and saved_revision != revision:
                        adopted = still_connected and (current_native is native
                                                       or self._native_history_complete(current_native or {}))
                detached = evidence = None
                if not adopted and self.local and candidate and (not activity or isinstance(seek, history_sync.RangeAnchor)):
                    detached = self._detached_history_view(session, candidate, recent=mode == 'recent')
                    if detached is not None and activity:
                        projected, complete, observed, proof = detached
                        with session.condition:
                            same_native = (session.state is native and session.connected and session.runtime == 'desktop'
                                           and self._range_scope(session) == proof.scope)
                        if not same_native or candidate['_historyRevision'] != revision:
                            detached = None
                        else:
                            projected = self._project_saved_tail(session, projected, native or {}, candidate, set())
                            detached = projected, complete, observed, proof
                    if detached is not None:
                        view, saved_complete, observation, evidence = detached
                        saved_revision = candidate['_historyRevision']
                        expected = candidate
                        # 게시하지 않은 조회도 확장으로 더 앞선 기록을 얻지 못하면 멈춘다.
                        first = next(iter(view['turns']), {})
                        messages = first.get('messages', ())
                        floor = (first.get('id'), first.get('itemsComplete'), len(messages),
                                 messages[0].get('id') if messages else None)
                        unchanged = unchanged or detached_floor == floor
                        detached_floor = floor
                if adopted or detached is not None:
                    partial_head = bool(view['turns'] and view['turns'][0].get('itemsComplete') is False)
                    partial_turns = {turn['id'] for turn in view['turns'] if turn.get('itemsComplete') is False}
                    expand_recent_process = (adopted and process_window and process_window.scope[-1] in partial_turns
                                             and expected and expected.get('historyReadSource') == 'native-index')
                    if adopted and process_candidate and process_candidate.scope[-1] not in partial_turns:
                        projection = session.history_timeline
                        projection.update(view, conversation=True)
                        replacements = self._replacement_process_groups(projection, options['key'],
                            process_candidate.scope[-1], process_candidate.children)
                        indexed_turn = next((turn for turn in ordered_turns(expected or {})
                            if turn.get('turnId') == process_candidate.scope[-1]), None)
                        if (replacements and indexed_turn and self._native_turn_items_complete(indexed_turn)
                                and expected.get('historyReadSource') in ('native-index', 'native-index-retained')):
                            with session.condition:
                                if (session.state is native and session.history_state is expected
                                        and process_candidate.scope[:2] == self._recent_process_owner(session)
                                        and _same_rollout_history(process_candidate.revision, saved_revision)):
                                    # 확대된 읽기로 그룹의 새 경계를 확인했다. 다음 최근 조회가
                                    # 같은 턴을 다시 잘라 이전 그룹을 되살리지 않게 한다.
                                    items = items_array(indexed_turn.get('items'))
                                    session.sync_recent_process_window = SimpleNamespace(
                                        scope=process_candidate.scope, revision=saved_revision,
                                        limit=len(items), tail=items[-1].get('id') if items else None,
                                        key=options['key'], children=process_candidate.children,
                                        native_revision=session.revision)
                            break
                    seek_process = local_desktop and mode == 'process' and bool(partial_turns)
                    # 실시간 턴의 연결 지점이 아직 저장되지 않았거나 부모 파일이 없으면
                    # 같은 요청에서 더 읽을 수 없다. 화면의 미완료 표시는 그대로 둔다.
                    if (self.local and refresh and not unavailable and candidate
                            and (candidate.get('_missingHistoryBase') or self._native_history_complete(candidate))):
                        break
                    if ((view.get('historyComplete') and not partial_head and not seek_process and not expand_recent_process)
                            or unavailable or unchanged and expanding
                            or (mode == 'recent' and (expected or {}).get('savedHistoryPartial') and not expand_recent_process)):
                        break
                    interval = (options['start'], options['end']) if self.local and mode == 'range' else None
                    if detached is not None or interval or (self.local and mode == 'older'):
                        projection = Timeline(session.tool_image_cache, track_changes=False)
                    else:
                        projection = session.sync_timeline if mode == 'recent' else session.history_timeline
                    projection.update(view, conversation=True, interval=interval)
                    projection.meta['syncPartialHead'] = partial_head
                    projection.meta['syncPartialTurns'] = partial_turns
                    group = projection.process_groups.get(options['key']) if seek_process else None
                    partial_process = bool(group and group[0]['turnId'] in partial_turns)
                    if adopted and local_desktop and partial_process and process_candidate is None:
                        with session.condition:
                            owner = self._recent_process_owner(session)
                            if (owner and session.state is native
                                    and expected and expected.get('historyReadSource') in ('native-index', 'native-index-retained')):
                                process_candidate = SimpleNamespace(scope=(*owner, group[0]['turnId']), revision=saved_revision,
                                    children=tuple(row['key'] for row in group))
                    if not partial_process and not expand_recent_process and (not history_sync.needs_older(projection, mode, options)
                            or (refresh and not partial_head and saved_complete)):
                        break
                    if (local_recent and incremental
                            and not expand_recent_process and expected and expected.get('historyReadSource') == 'native-index'):
                        opening = history_sync.live_input(projection)
                        with session.condition:
                            same_source = session.state is native and self._recent_process_owner(session) == live_owner
                        if (same_source and opening and opening['key'] == anchor and opening['turnId'] not in partial_turns
                                and opening['version'] == options['known'][anchor]
                                and not self._missing_saved_messages(native, activity, view)):
                            view = {**view, 'syncLiveTail': True}
                            break
                    if not partial_process and not expand_recent_process and view.get('historyComplete') and not partial_head:
                        break
                    # 공용 저장본은 다른 조회가 더 작은 창으로 교체할 수 있다. 현재 창에서
                    # 모자란 크기만 확장한다. 아직 시도하지 않은 이전 한도를 두 배로 늘리지 않는다.
                    indexed = (expected or {}).get('historyReadSource') in ('native-index', 'native-index-retained')
                    if expected is not None and not indexed:
                        if local_recent:
                            break
                        if refresh or len(ordered_turns(expected)) >= saved_limit:
                            saved_limit += max(20, saved_limit)
                        expanding = refresh = True
                        continue
                    if not refresh and expected is not None:
                        held = sum(len(items_array(turn.get('items'))) for turn in ordered_turns(expected))
                        if held < item_limit:
                            expanding = refresh = True
                            continue
                        item_limit = held
                    if self.local and mode == 'range' and (expected or {}).get('historyReadSource') == 'native-index':
                        missing = next((options[k] for k in ('start', 'end')
                                        if options[k] not in projection.directory.positions), None)
                        locate_interval = (seek is None and missing == options['start']
                                           and options['end'] not in projection.directory.positions)
                        seek = history_sync.RangeAnchor(missing or options['start'], progress=session.range_advanced)
                        item_limit = max(item_limit, sum(len(items_array(turn.get('items'))) for turn in ordered_turns(expected)))
                    elif (self.local and mode == 'older' and item_limit >= 140
                          and (expected or {}).get('historyReadSource') == 'native-index'):
                        seek = history_sync.RangeAnchor(options['before'], earlier=options.get('limit', 20))
                        item_limit = max(item_limit, sum(len(items_array(turn.get('items'))) for turn in ordered_turns(expected)))
                    elif (self.local and mode in ('process', 'body') and item_limit >= 140
                          and not process_candidate and not partial_process
                          and (expected or {}).get('historyReadSource') == 'native-index'):
                        # A reconnect drops all location hints. Reconstruct a
                        # deep cursor without turning it into the new live tail.
                        seek = history_sync.RangeAnchor(options['key'], detail=mode=='body')
                    elif (local_recent and not incremental and process_window is None and item_limit >= 140
                          and (expected or {}).get('historyReadSource') == 'native-index'):
                        seek = history_sync.RecentAnchor()
                    if expand_recent_process and process_window.tail:
                        items = items_array(ordered_turns(expected)[-1].get('items'))
                        tail_positions = [i for i, row in enumerate(items) if row.get('id') == process_window.tail]
                    else:
                        tail_positions = []
                    if len(tail_positions) == 1:
                        # 같은 턴의 마지막 확인 항목이 있으면 추가된 항목 수만큼만 확장한다.
                        item_limit = max(item_limit + 1, process_window.limit + len(items) - tail_positions[0] - 1)
                    else:
                        item_limit += max(100, item_limit)
                    expanding = refresh = True
                    continue
            # 다른 조회가 먼저 저장본을 갱신했다. 잘린 창을 끝으로 보고하거나
            # 읽지 않은 revision을 알리는 대신, 제한적으로 다시 읽는다.
            races += 1
            if races == 3:
                raise history_sync.SyncCursorChanged('The saved history changed while reading this page')
            if mode == 'recent' or isinstance(seek, history_sync.RangeAnchor):
                try:
                    revision = self.store.history_revision(session.id)
                except (OSError, RemoteUnavailable, StoreUnavailable):
                    unavailable = True
            # 최신 개정판이 이미 게시됐다면 같은 원본을 또 열 필요가 없다.
            refresh, expanding = mode != 'recent', False
        if refresh or mode != 'recent' or evidence is not None:
            revision = saved_revision
        if mode == 'recent' and (activity is None or self._missing_saved_messages(native, activity, view)):
            revision = unread_revision if unread_revision != revision else None
        if local_recent and live_owner and expected and expected.get('historyReadSource') == 'native-index':
            last = next(reversed(ordered_turns(expected)), {})
            if last.get('turnId') and last.get('status') == 'inProgress' and self._native_turn_items_complete(last):
                view = {**view, 'syncLiveSize': (last['turnId'], len(items_array(last.get('items'))))}
        return revision, view, observation, evidence

    def _sync_queue_snapshot(self, thread_id, provider):
        with self.submit_lock:
            if not any(key.startswith(thread_id + ':') and row.get('status') in ('queued', 'unknown')
                       for key, row in self.submissions.items()):
                return {'draftAccountIdentity': '', 'submissions': []}
        account = self._draft_account_identity({'provider': provider})
        hidden = self._goal_activation_ids(thread_id)
        with self.submit_lock:
            entries = [(key.rsplit(':', 1)[1], dict(row)) for key, row in self._account_submissions(thread_id, account)
                       if row.get('status') in ('queued', 'unknown')]
        submissions = [
            {'id': identifier, 'version': queue_version(identifier, row)}
            for identifier, row in entries if identifier not in hidden and not row.get('goalActivation')]
        return {'draftAccountIdentity': account if submissions else '', 'submissions': submissions}

    def _goal_data_revision(self):
        if self.local:
            directory = self.codex_home
            return tuple(history_sync.watch_file(directory / name) for name in ('goals_1.sqlite', 'goals_1.sqlite-wal'))
        return None

    def _sync_source_version(self, thread_id, observation, revision, queue_meta):
        provider, control = observation
        return history_sync.digest([thread_id, provider, control, revision, self._goal_data_revision(), queue_meta])

    def performance_counts(self):
        counts = {'sessions': len(self.live), 'output_cache_bytes': TOOL_IMAGE_CACHE.output_bytes,
                  'image_cache_bytes': TOOL_IMAGE_CACHE.image_bytes,
                  'history_cache_entries': len(getattr(self.store, 'history_cache', ()))}
        if self.lock.acquire(blocking=False):
            try:
                sessions = list(self.live.values())
            finally:
                self.lock.release()
            counts['timeline_rows'] = sum(len(t.rows) for s in sessions
                                          for t in (s.timeline, s.sync_timeline, s.history_timeline))
        return counts

    def timeline_read(self, thread_id, mode='page', **options):
        kind = options.get('sync_mode') or mode
        with gateway_metrics.measure(kind), history_memory.reading() if kind != 'watch' else nullcontext():
            try:
                return self._measured_timeline_read(thread_id, mode, **options)
            except (HistoryRevisionChanged, HistorySegmentChanged) as exc:
                if mode != 'sync':
                    raise
                if isinstance(exc, HistoryRevisionChanged) and exc.current is not None:
                    raise history_sync.HistoryReadBusy() from exc
                raise history_sync.SyncCursorChanged(str(exc)) from exc

    def _measured_timeline_read(self, thread_id, mode='page', **options):
        sync_mode = options.pop('sync_mode', None)
        if sync_mode != 'process':
            return self._read_timeline(thread_id, mode, sync_mode, options)
        started = time.monotonic()
        trace = {'path': 'session', 'wait_ms': 0.0}
        direction = ('earlier' if options.get('before') else 'latest' if options.get('after') == 'latest'
                     else 'later' if options.get('after') else 'first')
        outcome = 'error'
        try:
            result = self._read_timeline(thread_id, mode, sync_mode, options, trace)
            outcome = 'ok'
            return result
        except history_sync.SyncCursorChanged:
            outcome = 'cursor_changed'
            raise
        except history_sync.HistoryReadBusy:
            outcome = 'busy'
            raise
        except TimeoutError:
            outcome = 'timeout'
            raise
        except (OSError, StoreUnavailable, RemoteUnavailable):
            outcome = 'source_unavailable'
            raise
        finally:
            # 기록의 내용, 요청 주소와 채팅 식별자는 로그에 남기지 않는다.
            elapsed = (time.monotonic() - started) * 1000
            if outcome != 'ok' or elapsed >= 1000:
                logging.getLogger(__name__).warning(
                    'Chat process sync direction=%s path=%s outcome=%s wait_ms=%.1f elapsed_ms=%.1f',
                    direction, trace['path'], outcome, trace['wait_ms'], elapsed)

    def _current_detail(self, session, options):
        """같은 연결·저장본에서 확인한 본문은 과거 범위 조회를 기다리지 않는다."""
        with self._history_slot(session.recent_lock, None):
            index = session.sync_timeline
            source = index.meta.get('syncProcessSource')
            position = index.positions.get(options['key'])
            if not source or source[1] is None or position is None or index.meta.get('syncStaleSource'):
                return None
            row = index.rows[position]
            if (not options.get('version') or options['version'] != row['version']
                    or row['turnId'] in index.meta.get('syncPartialTurns', ())):
                return None
            sequence = index.sequence
            with session.condition:
                if session.sequence != sequence or self._recent_process_owner(session) != source[0]:
                    return None
                scope = self._range_scope(session)
                indexed = (session.history_state or {}).get('historyReadSource') == 'native-index'
            result = history_sync.body(index, **options)
            evidence = index.detail_image_evidence.get(result['key'], ())
            views = {result['key']: index.image_views.get(result['key'], ())}
            media = [{'type': 'ImageView', 'path': path} for path in views[result['key']]]
            cwd = index.meta.get('cwd')
        def same_revision():
            try:
                return self.store.history_revision(session.id) == source[1]
            except (OSError, RemoteUnavailable, StoreUnavailable):
                return False

        if not same_revision():
            return None
        if 'fileIndex' in result:
            result['files'] = []
        elif not result.get('notModified'):
            self._annotate_upload_attachments(session, [result])
            self._timeline_files(result, cwd, [{'type': 'agentMessage', 'text': result['text']}], media)
            if not same_revision():
                return None
        with session.condition:
            if session.sequence != sequence or self._recent_process_owner(session) != source[0]:
                return None
            if not indexed and session.tool_images_sequence == sequence:
                session.tool_images.update({a['desktopId']: a for a in evidence})
        if indexed and 'fileIndex' not in result and not result.get('notModified'):
            self._remember_history_links(session, scope, source[1], result, [row], views, True, cwd, indexed=True,
                                         images={a['desktopId']: a for a in evidence})
        return result

    @staticmethod
    @contextmanager
    def _history_slot(lock, trace, timeout=6, *, progress=None):
        # 클라이언트가 재시도한 뒤에도 수십 초 전 조회가 대기열에 누적되지 않게 한다.
        started = time.monotonic()
        observed = progress() if progress else None
        for attempt in range(3):
            acquired = lock.acquire(timeout=timeout)
            if acquired or not progress or attempt == 2:
                break
            # Multiple ranges can use the same verified scan. Allow another
            # wait only while that very scan advances, within the client's
            # 30-second deadline. Never extend a stalled or unrelated read.
            current = progress()
            if (not current or not current[1] or
                    observed and (observed[0] != current[0] or observed[1] >= current[1])):
                break
            observed = current
        elapsed = (time.monotonic() - started) * 1000
        gateway_metrics.note(wait_ms=round(elapsed))
        if trace is not None:
            trace['wait_ms'] += elapsed
        if not acquired:
            raise history_sync.HistoryReadBusy()
        try:
            yield
        finally:
            lock.release()

    def _shared_history_read(self, session, mode, options, read, trace):
        # 같은 연결과 저장본의 동시 요청만 합친다. 완료 후에는 결과를 보관하지 않는다.
        with session.condition:
            owner = self._recent_process_owner(session)
            revision = session.watch_revision
        if not owner:
            return read()

        def checked_read():
            result = read()
            with session.condition:
                if owner != self._recent_process_owner(session):
                    raise history_sync.HistoryReadBusy()
            return result

        try:
            stamp = self.store.history_revision(session.id)
        except (OSError, RemoteUnavailable, StoreUnavailable):
            return checked_read()
        key = (owner, revision, mode, json.dumps([stamp, options], sort_keys=True))
        with session.condition:
            pending = session.history_reads.get(key)
            if pending is None:
                session.history_reads[key] = leader = Future()
        if pending is not None:
            started = time.monotonic()
            gateway_metrics.note(joined=1)
            try:
                result = pending.result(timeout=6)
            except FutureTimeoutError as exc:
                raise history_sync.HistoryReadBusy() from exc
            finally:
                gateway_metrics.note(wait_ms=round((time.monotonic() - started) * 1000))
                if trace is not None:
                    trace['path'] = 'joined'
                    trace['wait_ms'] += (time.monotonic() - started) * 1000
            try:
                if self.store.history_revision(session.id) != stamp:
                    raise history_sync.HistoryReadBusy()
            except (OSError, RemoteUnavailable, StoreUnavailable) as exc:
                raise history_sync.HistoryReadBusy() from exc
            with session.condition:
                if owner != self._recent_process_owner(session) or revision != session.watch_revision:
                    raise history_sync.HistoryReadBusy()
            return copy.deepcopy(result)
        try:
            result = checked_read()
            leader.set_result(result)
            return result
        except BaseException as exc:
            leader.set_exception(exc)
            raise
        finally:
            with session.condition:
                del session.history_reads[key]

    @contextmanager
    def _range_waiter(self, session, options=None):
        # Only readers already queued for this chat may share a deep scan.
        # Neither the session nor a completed request keeps a history cache.
        ticket = object()
        with session.condition:
            session.pending_ranges[ticket] = SimpleNamespace(
                owner=session.history_owner(), interval=(options['start'], options['end']) if options else None,
                changed=False, window=None)
        try:
            yield ticket
        finally:
            with session.condition:
                session.pending_ranges.pop(ticket, None)
                if session.active_range and session.active_range.ticket is ticket:
                    session.active_range = None

    @staticmethod
    def _range_scope(session):
        return session.sequence, session.watch_revision, *session.history_owner()

    def _checked_history_scope(self, session, evidence):
        # Called under session.condition. A newer native page can now cover
        # turns read independently from disk, even under the same connection.
        scope = self._range_scope(session)
        if evidence is not None:
            if scope[2:] != evidence.scope[2:]:
                raise history_sync.SyncCursorChanged('The desktop connection changed during a history read')
            if scope[1] != evidence.scope[1] and any(
                    not self._outside_loaded_tail(session, turn)
                    for turn in getattr(evidence, 'located_turns', ())):
                raise history_sync.SyncCursorChanged('The desktop now covers the saved interval')
        return scope

    def _check_history_delivery(self, session, revision, evidence):
        # Validate after disk I/O, including for a cached body or a single
        # diff which skips file link resolution.
        try:
            current = self.store.history_revision(session.id)
        except (OSError, RemoteUnavailable, StoreUnavailable):
            current = None
        with session.condition:
            scope = self._checked_history_scope(session, evidence)
        if evidence is not None and not _same_rollout_history(revision, current):
            raise history_sync.SyncCursorChanged('The saved history changed before delivery')
        return scope, current

    def _waiting_range(self, session, ticket, options):
        with session.condition:
            session.active_range = SimpleNamespace(ticket=ticket, owner=session.history_owner(), blocks=0,
                                                   interval=(options['start'], options['end']))
            pending = session.pending_ranges.pop(ticket)
            if pending.changed:
                # All callers already waiting on the same invalidated bounds
                # must refresh, not repeat the invalid scan one after another.
                raise history_sync.SyncCursorChanged('The saved history changed while waiting for this page')
            shared = pending.window
            if not shared or shared.scope != self._range_scope(session):
                return None
        try:
            revision = self.store.history_revision(session.id)
            if not _same_rollout_history(shared.source[0], revision):
                return None
        except (OSError, RemoteUnavailable, StoreUnavailable):
            return None
        # 추가 쓰기 중 공유한 구간은 확인된 행만 반환할 수 있다.
        # 새로 들어온 항목의 부재나 삭제를 이 구간에서 판단하지 않는다.
        if ((revision != shared.source[0] or not shared.index.meta.get('syncSourceComplete'))
                and history_sync.needs_older(shared.index, 'range', options)):
            return None
        if getattr(shared.source[3], 'interval', False) and any(
                not shared.index.directory.contains(key) for key in options.get('known') or ()):
            return None
        gateway_metrics.note(joined=1)
        return shared

    @contextmanager
    def _concurrent_interval(self, session, options):
        # One small, independently verified interval can finish while a
        # different request proves an absent key. Identical queries still join.
        with session.condition:
            active = session.active_range
            key = options.get('key')
            eligible = (active and active.owner == session.history_owner()
                        and (session.history_state or {}).get('historyReadSource') == 'native-index')
            if eligible and key is None:
                # A previous web screen can include saved turns older than
                # the native tail. _located_interval checks that tail directly.
                eligible = active.interval != (options['start'], options['end'])
        if not eligible or not session.short_range_lock.acquire(blocking=False):
            yield None
            return
        try:
            if key is None:
                yield self._located_interval(session, options, concurrent=True)
            else:
                yield self._located_turn(session, options, concurrent=True)
        finally:
            session.short_range_lock.release()

    def _located_interval(self, session, options, *, concurrent=False):
        # A past interval must be strictly before the first native turn. A
        # paged snapshot cannot arbitrate an overlapping or missing cursor.
        with session.condition:
            scope = self._range_scope(session)
            before = None
            if session.connected:
                native = session.state or {}
                if session.runtime != 'desktop' or self._native_history_complete(native):
                    return None
                before = next(iter(ordered_turns(native)), {}).get('turnId')
                if not before:
                    return None
        key = options.get('key')
        interval = (key, key) if key else (options['start'], options['end'])
        locate = history_sync.interval_locator(*interval, before=before, detail=bool(key))
        try:
            saved = self.store.indexed_turns(session.id, locate=locate, concurrent=concurrent)
        except (OSError, StoreUnavailable, StoreMissing):
            return None
        if not saved:
            return None
        turns = ordered_turns(saved)
        with session.condition:
            # Loading another saved page advances only the view sequence.
            # The native revision and connection must still match, and this
            # independent interval can only supply positively verified keys.
            current = self._range_scope(session)
            if (not turns or scope[1:] != current[1:] or any(
                    not self._outside_loaded_tail(session, turn['turnId']) for turn in turns)):
                return None
            scope = current
        snapshot = self._detached_history_view(session, saved, recent=False, located_turn=turns[0]['turnId'])
        if not snapshot:
            return None
        view, _, _, evidence = snapshot
        # Publishing a newer saved page changes only the view sequence. The
        # indexed lookup has its own revision and still needs the same native
        # watch, connection and owner throughout the snapshot.
        if evidence.scope[1:] != scope[1:]:
            return None
        if key:
            # The single-turn projection below must still locate the exact
            # command, validate its version and resolve any page cursor.
            if len(turns) != 1 or not self._native_turn_items_complete(turns[0]):
                return None
            return saved['_historyRevision'], {**view, 'historyComplete': False}, None, evidence
        projection = Timeline(session.tool_image_cache, track_changes=False)
        projection.update(view, conversation=True, interval=interval)
        # A key hint is never sufficient for a reset or deletion.
        if (not projection.conversation_rows or history_sync.needs_older(projection, 'range', options)
                or any(not projection.directory.contains(key) for key in options.get('known') or ())):
            return None
        evidence.interval = True
        return saved['_historyRevision'], {**view, 'historyComplete': False}, None, evidence

    def _history_location(self, session, scope, hint, *, resource=False, concurrent=False):
        # A hint is an address, never a cached reply. After a pure append
        # reload the completed turn from the current index under the same owner.
        if not hint or hint[0] != (scope[2:] if resource else scope):
            return None
        revision, turn_id = hint[1:3]
        try:
            current = self.store.history_revision(session.id)
            if not _same_rollout_history(revision, current):
                return None
            revision = current
            saved = self.store.indexed_turns(session.id, turn_id=turn_id, resource=resource, concurrent=concurrent)
        except (OSError, StoreUnavailable, StoreMissing):
            return None
        if not saved or saved.get('id') != session.id or saved.get('_historyRevision') != revision:
            return None
        if resource and history_sync.digest(saved.get('cwd')) != hint[3]:
            return None
        turns = ordered_turns(saved)
        allowed = INDEXED_RESOURCE_STATUSES if resource else ('completed',)
        if (len(turns) != 1 or turns[0].get('turnId') != turn_id or turns[0].get('status') not in allowed
                or not self._native_turn_items_complete(turns[0])):
            return None
        return scope, revision, turn_id, saved, hint

    @staticmethod
    def _saved_tool_preview(session, saved, key, identifier):
        # Reconstruct only the recorded call within its revalidated turn.
        # A cache hit or the same image under another call is not sufficient.
        view = normalize_state(saved, False, image_cache=session.tool_image_cache, process_bodies=False)
        projection = Timeline(session.tool_image_cache, track_changes=False)
        projection.update({**view, 'sequence': 0}, conversation=True, retain_attachments=True)
        if key not in projection.positions:
            return None
        if key in projection.detail_sources:
            projection.detail(projection.cursor(key))
        attachments = projection.detail_image_evidence.get(key) or projection.source_attachments.get(key, ())
        for attachment in attachments:
            if attachment.get('type') == 'toolImage' and attachment.get('desktopId') == identifier:
                raw = session.tool_image_cache.preview(attachment)
                if raw is not None:
                    return {'previewBytes': raw, 'previewMime': attachment['mime'],
                            'previewSha256': identifier, 'name': attachment['name']}
        return None

    def _history_resource(self, session, kind, identifier):
        missing = KeyError('이 채팅의 이전 기록에서 파일을 찾을 수 없습니다.')
        with session.condition:
            scope = self._range_scope(session)
            hint = session.history_links.get((kind, identifier))
        location = self._history_location(session, scope, hint, resource=True)
        if not location:
            raise missing
        scope, revision, turn_id, saved, hint = location

        def check_reference():
            # A live status update does not invalidate an independently
            # verified older file. Recheck the exact grant on both sides of I/O.
            with session.condition:
                cwd = (session.state or {}).get('cwd') if session.connected else None
                if (session.history_owner() != scope[2:] or session.history_links.get((kind, identifier)) != hint
                        or (cwd and cwd != saved.get('cwd')) or not self._outside_loaded_tail(session, turn_id)):
                    raise missing

        check_reference()
        if kind == 'tool':
            result = self._saved_tool_preview(session, saved, hint[4], identifier)
        elif kind == 'image':
            paths = referenced_model_images(saved, image_views_only=True)
            paths.update(path for path in self._native_user_image_paths(ordered_turns(saved))
                         if path.is_absolute() and not str(path).startswith(('//', '\\\\')))
            result = self._read_saved_image(session, identifier, paths, revision)
        elif kind == 'visualization':
            paths = visualization_paths(item.get('text', '') for turn in ordered_turns(saved)
                                        for item in items_array(turn.get('items'))
                                        if item.get('type') in ('agentMessage', 'assistantMessage'))
            path = next((p for p in paths if visualization_id(p) == identifier), None)
            result = read_visualization(path, saved.get('cwd'), self.store.home) if path else None
        else:
            result = artifact_paths(saved, self.store.home).get(identifier)
        try:
            if result is None or self.store.history_revision(session.id) != revision:
                raise missing
        except (OSError, StoreUnavailable, StoreMissing):
            raise missing from None
        check_reference()
        return result

    def _located_turn(self, session, options, *, concurrent=False):
        key = options['key']
        with session.condition:
            # Capture the address and its scope once. A simultaneous recent
            # refresh may empty the map before the indexed reader starts.
            scope = self._range_scope(session)
            hint = session.history_locations.get(key)
            indexed = (session.history_state or {}).get('historyReadSource') == 'native-index'
        if not hint:
            # Reconnection drops the address map. Look for the old turn by
            # metadata before expanding everything from the tail to that turn.
            if not indexed or (not concurrent and (key in session.sync_timeline.positions
                                                   or key in session.sync_timeline.conversation_positions)):
                return None
            return self._located_interval(session, options, concurrent=concurrent)
        location = self._history_location(session, scope, hint, concurrent=concurrent)
        if not location:
            return None
        scope, revision, turn_id, saved, _ = location
        with session.condition:
            if not self._outside_loaded_tail(session, turn_id):
                return None
        snapshot = self._detached_history_view(session, saved, recent=False, located_turn=turn_id)
        if snapshot is None:
            return None
        view, _, observation, evidence = snapshot
        with session.condition:
            if (scope[1:] != evidence.scope[1:] or self._range_scope(session)[1:] != scope[1:]
                    or not self._outside_loaded_tail(session, turn_id)):
                return None
        # A partial or replaced desktop turn needs the ordinary reconciliation.
        turns = [t for t in view['turns'] if t['id'] == turn_id and t.get('itemsComplete', True)
                 and t.get('status') == 'completed']
        if len(turns) != 1:
            return None
        return revision, {**view, 'turns': turns, 'historyComplete': False}, observation, evidence

    def _read_timeline(self, thread_id, mode, sync_mode, options, trace=None):
        recent_started = time.monotonic() if sync_mode == 'recent' and self.local else None
        session = (self.session(thread_id, background=True, attach=False) if sync_mode
                   else self.session(thread_id, background=True))
        recover_live_process = False
        if self.local and sync_mode == 'body':
            detail = self._current_detail(session, options)
            if detail is not None:
                return detail
        if sync_mode == 'process' and (options.get('after') == 'latest' or self.local):
            # The live process button is served from its confirmed current
            # index even when a separate history range is being reconstructed.
            trace['path'] = 'recent'
            with self._history_slot(session.recent_lock, trace):
                projection = session.sync_timeline
                group = projection.process_groups.get(options['key'])
                partial = group and (group[0]['turnId'] in projection.meta.get('syncPartialTurns', ()) if self.local
                                    else projection.meta.get('syncPartialHead') and group[0]['turnId'] == projection.rows[0]['turnId'])
                # 실행 중인 묶음의 이전 페이지도 현재 연결에서 확인한 경계라면
                # 별도의 전체 기록 조회가 끝나기를 기다릴 필요가 없다.
                before = options.get('before')
                source = projection.meta.get('syncProcessSource')
                sequence = projection.sequence
                with session.condition:
                    owner = self._recent_process_owner(session)
                    hint = self._live_window(session) if self.local else None
                    live_read = bool(before or options.get('after') == 'latest')
                    recover_live_process = bool(live_read and hint and options['key'] in hint.groups)
                    # 완료된 작업은 동일한 연결에서 읽은 온전한 턴과 같은 원본일 때만 재사용한다.
                    finished = (self.local and group and not partial and group[-1].get('turnStatus') == 'completed'
                                and group[-1].get('turnCompletionKnown') is not False and owner and source
                                and source[0] == owner and source[1] is not None and not projection.meta.get('syncStaleSource')
                                and session.sequence == sequence)
                running = (live_read and group and not partial and group[-1].get('turnStatus') == 'inProgress'
                           and (not before or source and source[0] == owner and any(row['key'] == before for row in group)))
            # 파일 경로 확인은 네트워크 드라이브를 기다릴 수 있다. 투영 자체가
            # 잠금을 다시 잡고 색인을 확인하며, 파일 조회 중에는 최신 창을 놓아 둔다.
            if running or finished:
                try:
                    result = self._timeline_projection(session, thread_id, mode, sync_mode, None, False,
                                                       options, recent_process=True, recent_sequence=sequence,
                                                       process_trace=trace)
                except history_sync.SyncCursorChanged:
                    # 과거 조회가 저장본의 일부만 게시한 사이에도 실행 중인 묶음을 복원한다.
                    recover_live_process = recover_live_process or bool(running and self.local and source and source[0] == owner)
                else:
                    valid_source = running
                    if finished:
                        try:
                            valid_source = self.store.history_revision(thread_id) == source[1]
                        except (OSError, StoreUnavailable, RemoteUnavailable):
                            valid_source = False
                    with session.condition:
                        if valid_source and self._recent_process_owner(session) == owner and (
                                running or session.sequence == sequence):
                            return result
        if sync_mode == 'watch':
            sync_revision, _, _, _ = self._sync_history_source(session, sync_mode, options)
            self._refresh_async(session)
            self._refresh_session_goal(session)
            observation = session.watch_state()
            queue_meta = self._sync_queue_snapshot(thread_id, observation[0])
            version = self._sync_source_version(thread_id, observation, sync_revision, queue_meta)
            return {'version': version, 'notModified': version == options.get('ifVersion')}

        goal_available = self._refresh_session_goal(session)
        source_lock = nullcontext()
        if sync_mode == 'recent' and self.local:
            source_lock = session.sync_recent_history_lock
        elif recover_live_process:
            source_lock = session.sync_live_process_lock
        elif sync_mode and sync_mode != 'recent':
            source_lock = session.sync_history_lock
        # 같은 화면 인덱스에 늦게 끝난 요청이 이전 스냅샷을 덮지 않게 한다.
        # 최신과 과거 조회는 서로의 디스크·SSH 읽기가 끝날 때까지 기다리지 않는다.
        if trace is not None:
            trace['path'] = 'live_history' if recover_live_process else 'history'
        source_ready = None

        def read():
            nonlocal source_ready
            if self.local and sync_mode in ('range', 'process', 'body') and not recover_live_process:
                with self._concurrent_interval(session, options) as located:
                    if located:
                        revision, view, _, evidence = located
                        try:
                            return self._timeline_projection(
                                session, thread_id, mode, sync_mode, revision, goal_available, options,
                                sync_view=view, history_evidence=evidence, process_trace=trace,
                                range_index=Timeline(session.tool_image_cache, track_changes=False)
                                if sync_mode == 'range' else None)
                        except history_sync.SyncCursorChanged:
                            if sync_mode == 'range':
                                raise
            if self.local and sync_mode == 'range':
                slot = self._history_slot(source_lock, trace, progress=session.range_progress)
                waiter = self._range_waiter(session, options)
            else:
                slot = self._history_slot(source_lock, trace) if self.local and sync_mode else source_lock
                waiter = nullcontext()
            with waiter as ticket, slot:
                if self.local and sync_mode in ('process', 'body'):
                    located = self._located_turn(session, options)
                    if located:
                        revision, view, _, evidence = located
                        try:
                            return self._timeline_projection(session, thread_id, mode, sync_mode, revision,
                                                             goal_available, options, sync_view=view,
                                                             history_evidence=evidence, process_trace=trace)
                        except history_sync.SyncCursorChanged:
                            pass  # A hint never proves a cursor is gone.
                shared = self._waiting_range(session, ticket, options) if ticket else None
                source = shared.source if shared else (self._sync_history_source(session, sync_mode, options)
                                                       if sync_mode else (None, None, None, None))
                sync_revision, sync_view, observation, history_evidence = source
                source_ready = time.monotonic() if recent_started is not None else None
                index = shared.index if shared else None
                if ticket and history_evidence is not None and not shared:
                    index = Timeline(session.tool_image_cache, track_changes=False)
                try:
                    result = self._timeline_projection(session, thread_id, mode, sync_mode, sync_revision, goal_available,
                                                       options, sync_view=sync_view, observation=observation,
                                                       range_index=index, history_evidence=history_evidence,
                                                       process_trace=trace)
                except history_sync.SyncCursorChanged:
                    if ticket and not shared:
                        with session.condition:
                            active = session.active_range
                            for pending in session.pending_ranges.values():
                                if pending.owner == active.owner and pending.interval == active.interval:
                                    pending.changed = True
                    raise
                if index is not None and not shared:
                    with session.condition:
                        if session.pending_ranges and self._range_scope(session) == history_evidence.scope:
                            window = SimpleNamespace(index=index, source=source, scope=self._range_scope(session))
                            for pending in session.pending_ranges.values():
                                if not pending.changed:
                                    pending.window = window
                return result

        if self.local and sync_mode in ('process', 'body'):
            return self._shared_history_read(session, sync_mode, options, read, trace)
        result = read()
        if recent_started is not None:
            finished = time.monotonic()
            if finished - recent_started >= 1:
                logging.getLogger(__name__).warning(
                    'Chat recent sync slow source_ms=%.1f projection_ms=%.1f',
                    (source_ready - recent_started) * 1000, (finished - source_ready) * 1000)
        return result

    def _timeline_projection(self, session, thread_id, mode, sync_mode, sync_revision, goal_available, options,
                             *, recent_process=False, recent_sequence=None, sync_view=None, observation=None,
                             history_evidence=None, process_trace=None, range_index=None):
        conversation = options.get('projection') == 'conversation' or mode == 'process' or bool(sync_mode)
        use_recent = sync_mode == 'recent' or recent_process
        if mode == 'detail':
            options.pop('projection', None)
        # Expand saved history only when the reader reaches its loaded edge.
        if mode == 'page' and options.get('before'):
            with session.timeline_lock, session.condition:
                position = (session.timeline.conversation_positions.get(options['before'].partition('.')[2])
                            if conversation else session.timeline.position(options['before']))
                near_edge = position is not None and position < options.get('limit', 20)
                expand = near_edge and not session.timeline.window_more and session.saved_view and not session.saved_view['historyComplete']
                if near_edge:
                    session.timeline_limit += max(1, min(100, options.get('limit', 20)))
                if expand:
                    session.history_limit += 5
            if expand:
                saved = self._saved_history(session)
                session.set_history(saved)
        index_lock = session.recent_lock if use_recent else session.timeline_lock
        # 작업 본문과 화면의 최신 상태가 같은 색인을 쓴다. 최초 확인과 다시 잡는
        # 경계 모두 대기를 제한해야 재연결 후 전송 상태 조회가 줄을 서지 않는다.
        with self._history_slot(index_lock, process_trace) if self.local and sync_mode else index_lock:
            stale_source = False
            if history_evidence is not None:
                try:
                    current_revision = self.store.history_revision(thread_id)
                except (OSError, RemoteUnavailable, StoreUnavailable):
                    current_revision = None
                if not _same_rollout_history(sync_revision, current_revision):
                    raise history_sync.SyncCursorChanged('The saved history changed while reading this page')
                stale_source = sync_revision != current_revision
            with session.condition:
                if self.local and sync_mode:
                    resident_scope = self._range_scope(session)
                    # Only the native index can reopen a specific turn. A
                    # raw saved prefix stays on its original revision guard.
                    resident_revision = (session.sync_history_revision
                                         if (session.history_state or {}).get('historyReadSource') == 'native-index'
                                         else None)
                if history_evidence is not None:
                    scope = self._checked_history_scope(session, history_evidence)
                    stale_source |= scope != history_evidence.scope
                session.access = self._access(session.origin, session)
                connected = session.connected
                permission_mode = linux_permissions.current_mode(session.state) if connected else None
            session.last_timeline_sync = bool(sync_mode)
            if history_evidence is not None:
                projection = range_index or Timeline(session.tool_image_cache, track_changes=False)
            else:
                projection = session.sync_timeline if use_recent else session.history_timeline if sync_mode else session.timeline
            if recent_process and (projection.sequence != recent_sequence or options['key'] not in projection.process_groups):
                raise history_sync.SyncCursorChanged('The process group has moved')
            if sync_view is not None:
                display = sync_view
            else:
                display = session.recent_view() if use_recent else session.timeline_view(conversation, sync_history=bool(sync_mode))
            authoritative_view = self._overlay_native_goal(session, thread_id, display)
            authoritative_view['access'] = dict(session.access)
            if recent_process and self.local and projection.sequence != authoritative_view['sequence']:
                # 다른 조회가 저장본을 잘라도 기존 화면의 묶음과 다음 페이지 경계는
                # 유지한다. 새 원본 확인은 이 요청 안에서만 하고 최근 조회가 화면을 교체한다.
                turn_id = projection.process_groups[options['key']][0]['turnId']
                if not any(turn['id'] == turn_id and turn.get('itemsComplete', True)
                           for turn in authoritative_view['turns']):
                    raise history_sync.SyncCursorChanged('The latest process needs its full history')
                projection = Timeline(session.tool_image_cache, track_changes=False)
            interval = (options['start'], options['end']) if range_index is not None else None
            projection.update(authoritative_view, limit=None if sync_mode else session.timeline_limit,
                              conversation=conversation, interval=interval)
            if sync_mode:
                projection.meta['syncPartialHead'] = bool(authoritative_view.get('turns') and
                    authoritative_view['turns'][0].get('itemsComplete') is False)
                projection.meta['syncPartialTurns'] = {turn['id'] for turn in authoritative_view['turns']
                                                      if turn.get('itemsComplete') is False}
                projection.meta['syncStaleSource'] = stale_source
                projection.meta['syncSourceComplete'] = bool(not stale_source and authoritative_view.get('historyComplete')
                    and not authoritative_view.get('loadingHistory')
                    and all(turn.get('itemsComplete', True) for turn in authoritative_view['turns']))
                if not recent_process:
                    projection.meta['syncSourceRevision'] = history_sync.digest(sync_revision)
                if sync_mode == 'recent':
                    projection.meta['syncLiveTail'] = bool(display.get('syncLiveTail'))
                    observed_sequence = history_evidence.scope[0] if history_evidence is not None else authoritative_view['sequence']
                    with session.condition:
                        owner = self._recent_process_owner(session) if session.sequence == observed_sequence else None
                    projection.meta['syncProcessSource'] = (owner, sync_revision) if owner else None
            # Goals/access may change independently of the history revision.
            projection.meta.update(goal=authoritative_view.get('goal'), access=authoritative_view['access'])
            # Annotate the full projection, not only the returned page. Otherwise
            # older pages briefly render raw localImage paths after an upgrade.
            self._annotate_upload_attachments(session, projection.rows)
            self._merge_submission_attachments(session, projection.rows)
            if mode == 'process':
                return {**projection.process(**options), 'files': []}
            if sync_mode:
                if stale_source and sync_mode in ('older', 'range'):
                    anchors = ('before',) if sync_mode == 'older' else ('start', 'end')
                    if any(options.get(anchor) not in projection.conversation_positions for anchor in anchors):
                        # 추가된 접두 바깥에 있는 커서는 오래된 원본으로 실종을 판정할 수 없다.
                        raise history_sync.SyncCursorChanged('The saved history changed while reading this page')
                if recent_process and (history_sync.needs_older(projection, 'process', options)
                        or self.local and projection.process_groups[options['key']][0]['turnId'] in projection.meta['syncPartialTurns']):
                    raise history_sync.SyncCursorChanged('The latest process needs its full history')
                queue_meta = self._sync_queue_snapshot(thread_id, observation[0]) if observation else None
                result = history_sync.read(projection, sync_mode, queue_meta=queue_meta, **options)
                if sync_mode == 'recent':
                    if self.local and owner:
                        opening = history_sync.live_input(projection)
                        if opening and any(row['key'] == opening['key'] for row in result['index']):
                            result['liveInput'] = opening['key']
                    if projection.meta['syncLiveTail']:
                        result['liveTail'] = True
                    with session.condition:
                        if self.local and owner and owner == self._recent_process_owner(session):
                            # 독립 응답에서 새로 생긴 작업 묶음도 공용 인덱스를 덮지 않고 복구한다.
                            if opening and opening['turnId'] not in projection.meta['syncPartialTurns']:
                                size_turn, size = display.get('syncLiveSize', (None, 0))
                                groups = frozenset(row['key'] for row in result['index']
                                                   if row.get('processCursor') and row['turnId'] == opening['turnId'])
                                session.sync_live_window = SimpleNamespace(scope=(*owner, opening['turnId']),
                                    size=size if size_turn == opening['turnId'] else 0, groups=groups)
                            else:
                                session.sync_live_window = None
                        window = session.sync_recent_process_window
                        if (not window or window.scope[:2] != self._recent_process_owner(session)
                                or not _same_rollout_history(window.revision, sync_revision)):
                            window = None
                    if window and any(row['turnId'] == window.scope[-1] for row in result['index']):
                        replacements = self._replacement_process_groups(projection, window.key, window.scope[-1], window.children)
                        if replacements and set(replacements).issubset(row['key'] for row in result['index']):
                            result['deleted'] = sorted({*result['deleted'], window.key})
                if observation:
                    result['sourceVersion'] = self._sync_source_version(thread_id, observation, sync_revision, queue_meta)
                if history_evidence is not None:
                    sequence, images = history_evidence.scope[0], history_evidence.images
                    if sync_mode == 'body' and result.get('attachments'):
                        # 뒤늦게 해석한 상세 원본도 실제로 반환한 사진의 증거가 된다.
                        images = {**images, **{attachment['desktopId']: attachment
                                              for attachment in projection.detail_image_evidence.get(result['key'], ())}}
                    visible_images = {attachment['desktopId']: images[attachment['desktopId']]
                                      for row in (*result.get('rows', ()), result)
                                      for attachment in row.get('attachments', ())
                                      if attachment.get('desktopId') in images}
                    # 임시 원본 전체를 사진 접근 목록으로 게시하지 않는다. 응답에서
                    # 참조한 증거만 그대로인 세션의 현재 확인 범위에 넣는다.
                    with session.condition:
                        scope = self._checked_history_scope(session, history_evidence)
                        if scope != history_evidence.scope and (result.get('reset') or result.get('deleted')):
                            raise history_sync.SyncCursorChanged('The desktop history changed during projection')
                        if (sync_mode in ('range', 'older', 'process') and history_evidence.indexed
                                and scope == history_evidence.scope and sync_revision is not None):
                            for row in result.get('index', ()):
                                if (row.get('turnStatus') == 'completed' and row.get('turnId')
                                        and self._outside_loaded_tail(session, row['turnId'])):
                                    session.history_locations[row['key']] = (scope, sync_revision, row['turnId'])
                            while len(session.history_locations) > 512:
                                session.history_locations.pop(next(iter(session.history_locations)))
            detail = mode == 'detail' or sync_mode == 'body'
            if detail:
                if not sync_mode:
                    result = projection.detail(**options)
                if result.get('notModified') or 'fileIndex' in result:
                    if history_evidence is not None:
                        self._check_history_delivery(session, sync_revision, history_evidence)
                    return {**result, 'files': []}
                evidence = projection.detail_image_evidence.get(result['key'], ())
                with session.condition:
                    if (history_evidence is None and
                            session.sequence == session.tool_images_sequence == authoritative_view['sequence']):
                        session.tool_images.update({attachment['desktopId']: attachment for attachment in evidence})
                self._annotate_upload_attachments(session, [result])
                file_items = [{'type': 'agentMessage', 'text': result['text']}]
            else:
                if not sync_mode:
                    result = projection.changes(**options) if mode == 'changes' else projection.page(**options)
                if sync_mode != 'process':
                    result['meta'] = dict(result['meta'], host=self.host,
                                          hostLabel=self.host_label,
                                          goalRuntimeAvailable=goal_available)
                    if linux_permissions.enabled(self.native_host):
                        result['meta']['linuxPermissionChecks'] = True
                        if connected:
                            result['meta']['permissionMode'] = permission_mode
                file_rows = history_sync.reference_rows(projection, result) if sync_mode else result['rows']
                file_items = [{'type': 'userMessage' if row['role'] == 'user' else 'agentMessage',
                               'text': row.get('text', ''), 'content': row.get('attachments', [])}
                              for row in file_rows if row['role'] in ('user', 'assistant')]
            cwd = authoritative_view.get('cwd')
            # Resolve only evidence in the displayed window, not the entire
            # native snapshot on every poll.
            if detail:
                file_rows = [projection.rows[projection.positions[result['key']]]]
            media_items = [{'type': 'ImageView', 'path': path}
                           for row in file_rows
                           for path in projection.image_views.get(row['key'], [])]
        # Resolve links in the delivered page, plus runtime ImageView evidence
        # retained separately from the paged message text.
        if not detail and sync_mode != 'process':
            result['meta']['draftAccountIdentity'] = self._draft_account_identity(authoritative_view)
        self._timeline_files(result, cwd, file_items, media_items)
        if not detail and sync_mode != 'process':
            self._submission_meta(session, result['meta'])
            result['meta']['forkedFrom'] = self._fork_origin(thread_id)
        # Resident pages can also return deletions, even when the native
        # tail already contains both endpoints. Guard those negative proofs.
        negative = result.get('reset') or result.get('deleted')
        if history_evidence is not None or self.local and sync_mode in ('range', 'older') and negative:
            # Attachment, file and submission lookups above can outlive the
            # connection that proved a deletion. Check again before delivery.
            scope, current = self._check_history_delivery(session, sync_revision, history_evidence)
            origin = history_evidence.scope if history_evidence is not None else resident_scope
            stale_source |= scope != origin or sync_revision is not None and current != sync_revision
            if (scope[2:] != origin[2:] or stale_source and negative
                    or history_evidence is None and display.get('sequence', origin[0]) != origin[0]):
                raise history_sync.SyncCursorChanged('The desktop history changed during file resolution')
            # A positive link can survive an append. It is only a hint, and
            # opening it revalidates the original turn in a fresh snapshot.
            if history_evidence is not None:
                self._remember_history_links(session, scope, sync_revision, result, file_rows,
                                             projection.image_views, detail, cwd, indexed=history_evidence.indexed,
                                             images=visible_images if sequence == scope[0] else None)
        if (self.local and sync_mode and history_evidence is None and resident_revision is not None
                and display.get('sequence') == resident_scope[0]):
            self._remember_history_links(session, resident_scope, resident_revision, result, file_rows,
                                         projection.image_views, detail, cwd)
        return result

    def _remember_history_links(self, session, scope, revision, result, rows, views, detail, cwd,
                                *, indexed=False, images=None):
        # Store identifiers and turn locations, never file paths, text or bytes.
        # Runtime photos and assistant-authored file links remain separate.
        links = {}
        references, diagrams = {}, {}
        for file in result.get('files', ()):
            if file.get('scope') != 'host':
                target = diagrams if file.get('visualization') else references
                for ref in file.get('references', ()):
                    target[ref] = file['id']
        root = history_sync.digest(cwd)
        for row in rows:
            if row.get('turnStatus') not in INDEXED_RESOURCE_STATUSES:
                continue
            entry = result if detail else row
            location = scope[2:], revision, row['turnId'], root
            for attachment in entry.get('attachments', ()):
                if attachment.get('desktopId') and attachment.get('type') in ('localImage', 'image'):
                    links['image', attachment['desktopId']] = location
                elif attachment.get('desktopId') and attachment.get('type') == 'toolImage':
                    links['tool', attachment['desktopId']] = (*location, row['key'])
            text = entry.get('text', '')
            if references:
                item = {'type': 'userMessage' if row['role'] == 'user' else 'agentMessage',
                        'text': text, 'content': entry.get('attachments', [])}
                for ref in message_file_references(item) | set(views.get(row['key'], ())):
                    if ref in references:
                        links['file', references[ref]] = location
            if diagrams and row['role'] == 'assistant':
                for ref in visualization_paths([text]):
                    if ref in diagrams:
                        links['visualization', diagrams[ref]] = location
        if not links and not images:
            return
        with session.condition:
            if session.history_owner() == scope[2:]:
                links = {key: value for key, value in links.items() if self._outside_loaded_tail(session, value[2])}
                session.history_links.update(links)
                while len(session.history_links) > 512:
                    session.history_links.pop(next(iter(session.history_links)))
                # Only terminal, independently retrievable turns can replace
                # the current view's image evidence with a location.
                if images and session.sequence == scope[0]:
                    if session.tool_images_sequence != session.sequence:
                        session.tool_images = {}
                    session.tool_images.update({key: image for key, image in images.items()
                                                if not indexed or ('tool', key) not in links})
                    session.tool_images_sequence = session.sequence

    def _timeline_files(self, result, cwd, file_items, media_items):
        file_state = {'cwd': cwd, 'turns': [
            {'items': file_items},
            {'items': media_items},
        ]}
        artifacts = artifact_paths(file_state, self.store.home) if self.local else {}
        result['files'] = [{'id': k, 'name': v['name'], 'reference': v['reference'], 'references': v['references'], 'image': v['image']} for k, v in artifacts.items()]
        result['files'] = visualization_files(file_state, host_file_links(file_state, result['files']))

    def _native_model_identity(self, cwd, provider):
        request = self.cli_sessions.client.request
        config = request('config/read', {'includeLayers': False, 'cwd': cwd}, replay_safe=True).get('config') or {}
        if not isinstance(config, dict):
            config = {}
        try:
            account = request('account/read', {'refreshToken': False}, replay_safe=True).get('account') or {}
        except AppServerError:
            account = {}
        if not isinstance(account, dict):
            account = {}
        try:
            local_auth = hashlib.sha256((self.codex_home/'auth.json').read_bytes()).hexdigest() if self.local else None
        except OSError:
            local_auth = None
        runtime_home = (self.cli_sessions.remote_home if self.cli_sessions.alias is not None
                        else self.codex_home)
        profile = (config.get('profiles') or {}).get(config.get('profile')) or {}
        if not isinstance(profile, dict):
            profile = {}
        effective = {**config, **profile}
        provider = provider or effective.get('model_provider') or 'openai'
        configured_catalog = (bool(effective.get('model_catalog_json')) and
                              provider == (effective.get('model_provider') or 'openai'))
        environment_identity = None
        if (hasattr(self.cli_sessions, 'model_environment_identity') and
                not configured_catalog and (Catalog.custom_provider(effective, provider) or
                                            account.get('type') == 'apiKey')):
            try:
                environment_identity = self.cli_sessions.model_environment_identity(config, provider, account, cwd=cwd)
            except (DaemonEnvironmentUnavailable, CatalogError) as exc:
                raise AppServerUnavailable('无法核验当前 CLI 后台服务的启动环境，请重新连接后刷新模型列表') from exc
        return ModelStore.key('codex-cli-models-v3', self.host, self.cli_sessions.alias,
                              str(runtime_home), cwd, provider, config, account, local_auth,
                              environment_identity)

    def _schedule_native_model_refresh(self, key, thread_id, cwd, provider, updated_at, replace=False):
        if thread_id is None or not self.observation_enabled():
            return
        with self.native_model_lock:
            if replace and key in self.native_model_timers:
                self.native_model_timers.pop(key).cancel()
            if self.closed.is_set() or key in self.native_model_timers:
                return
            delay = max(1, updated_at + MODEL_REFRESH_SECONDS - time.time())
            def due():
                with self.native_model_lock:
                    self.native_model_timers.pop(key, None)
                    if key in self.native_model_refreshing or self.closed.is_set() or not self.observation_enabled():
                        return
                    self.native_model_refreshing.add(key)
                try:
                    if self._native_model_identity(cwd, provider) == key:
                        self._native_models(thread_id, cwd, provider, refresh=True)
                except (OSError, ValueError, AppServerError):
                    pass
                finally:
                    with self.native_model_lock:
                        self.native_model_refreshing.discard(key)
                    if not self.closed.is_set() and self.observation_enabled():
                        try:
                            record = self.native_model_store.read(key)
                        except (OSError, sqlite3.DatabaseError, ValueError):
                            record = None
                        if record:
                            self._schedule_native_model_refresh(key, thread_id, cwd, provider,
                                                                max(record[0], time.time()-MODEL_REFRESH_SECONDS+300))
            timer = threading.Timer(delay, due)
            timer.daemon = True
            self.native_model_timers[key] = timer
            timer.start()

    def _native_models(self, thread_id, cwd, provider, refresh=False):
        stable = ModelStore.directory

        identity = self._native_model_identity(cwd, provider)
        try:
            persisted = self.native_model_store.read(identity)
        except (OSError, sqlite3.DatabaseError, ValueError):
            persisted = None
        if persisted and not refresh:
            self._schedule_native_model_refresh(identity, thread_id, cwd, provider, persisted[0])
            return {**stable(persisted[1]), 'cache': {'state': 'fresh' if time.time()-persisted[0] < MODEL_REFRESH_SECONDS else 'stale',
                                                    'updatedAt': persisted[0], 'identity': identity}}
        with self.native_model_lock:
            lock = self.native_model_reads.setdefault(identity, threading.Lock())
        with lock:
            if not refresh:
                try:
                    persisted = self.native_model_store.read(identity)
                except (OSError, sqlite3.DatabaseError, ValueError):
                    persisted = None
                if persisted:
                    return {**stable(persisted[1]), 'cache': {'state': 'fresh', 'updatedAt': persisted[0], 'identity': identity}}
            try:
                value = (self.cli_sessions.model_catalog(cwd, provider) if thread_id is None else
                         self.cli_sessions.get_kind(thread_id, 'models', refresh=refresh,
                                                    query='', offset=0, limit=200, ids=None))
            except (OSError, ValueError, AppServerError):
                if self._native_model_identity(cwd, provider) != identity:
                    raise CatalogIdentityChanged('账号身份已变化，请重新读取模型列表')
                if persisted:
                    return {**stable(persisted[1]), 'modelError': '모델 목록 새로 고침에 실패했습니다. 마지막 결과가 유지되었습니다.',
                            'cache': {'state': 'stale', 'updatedAt': persisted[0], 'identity': identity}}
                return {'models': [], 'modelError': '모델 디렉터리를 일시적으로 사용할 수 없습니다. 모델을 수동으로 채울 수 있습니다.',
                        'fastMode': {'allowed': False}, 'cache': {'state': 'unavailable', 'identity': identity}}
            if self._native_model_identity(cwd, provider) != identity:
                raise CatalogIdentityChanged('账号身份已变化，请重新读取模型列表')
            if not value.get('models') and not value.get('modelError'):
                value = {**value, 'modelError': '모델 디렉터리를 일시적으로 사용할 수 없습니다. 모델을 수동으로 채울 수 있습니다.'}
            if not value.get('modelError'):
                try:
                    updated_at = self.native_model_store.write(identity, stable(value))
                    self._schedule_native_model_refresh(identity, thread_id, cwd, provider, updated_at, replace=True)
                except (OSError, sqlite3.DatabaseError):
                    updated_at = time.time()
            elif persisted:
                return {**stable(persisted[1]), 'modelError': value['modelError'],
                        'cache': {'state': 'stale', 'updatedAt': persisted[0], 'identity': identity}}
            if self._native_model_identity(cwd, provider) != identity:
                raise CatalogIdentityChanged('账号身份已变化，请重新读取模型列表')
            return {**value, 'cache': {'state': 'fresh', 'updatedAt': updated_at, 'identity': identity}} if not value.get('modelError') else {
                **value, 'cache': {'state': 'unavailable', 'identity': identity}}

    def catalog(self, thread_id, refresh=False, kind=None, query='', offset=0, limit=200, ids=None):
        session = self.session(thread_id, attach=False, background=True)
        if session.origin not in ('cli', 'ide'):
            try:
                session = self.session(thread_id, attach=False)
            except FileNotFoundError:
                # A stale rollout path must not hide the selected entry's models.
                # The first read already verified this thread's database metadata.
                pass
        with session.condition:
            state = session.state if session.connected else session.history_state or session.state or {}
            native = session.origin in ('cli', 'ide') and session.runtime == 'cli' and session.connected
            if session.origin in ('cli', 'ide') and not session.connected:
                raise ValueError('请先继续此会话，再读取模型或 Skill')
            cwd = state.get("cwd") or session.saved_cwd
            model = state.get("latestModel")
            effort = (_turn_effort(state) if session.connected else
                      state.get('latestReasoningEffort') or (state.get('latestThreadSettings') or {}).get('effort'))
            provider = state.get('modelProvider') or session.saved_provider
        if native:
            if kind in ('models', 'skills'):
                value = (self._native_models(thread_id, cwd, provider, refresh=refresh) if kind == 'models' else
                         self.cli_sessions.get_kind(thread_id, kind, refresh=refresh, query=query,
                                                    offset=offset, limit=limit, ids=ids))
                return {**value, 'kind': kind, **({'currentModel': model or value.get('currentModel'),
                        'currentEffort': effort or value.get('currentEffort')} if kind == 'models' else {})}
            models = self._native_models(thread_id, cwd, provider, refresh=refresh)
            skills = self.cli_sessions.get_kind(thread_id, 'skills', refresh=refresh)
            return {**models, **skills, 'currentModel': model or models.get('currentModel'),
                    'currentEffort': effort or models.get('currentEffort')}
        if kind in ('models', 'skills'):
            value = self.catalog_reader.get_kind(
                kind, cwd, refresh=refresh, provider=provider,
                **({'query':query, 'offset':offset, 'limit':limit, 'ids':ids} if kind == 'skills' else {}))
            if kind == 'models':
                with session.condition:
                    view = session.view()
                return {**value, 'kind': 'models', 'currentModel': model or value.get('currentModel'),
                        'currentEffort': effort or value.get('currentEffort'),
                        'fastMode': {**value.get('fastMode', {}), 'allowed': view.get('provider') == value.get('fastMode', {}).get('provider', 'openai') and value.get('fastMode', {}).get('allowed') is True},
                        **({'currentServiceTier': view['serviceTier']} if 'serviceTier' in view else {})}
            return {**value, 'kind': 'skills'}
        catalog = self.catalog_reader.get(cwd, refresh=refresh, provider=provider)
        with session.condition:
            view = session.view()
        return {**catalog, "currentModel": model or catalog.get("currentModel"),
                "currentEffort": effort or catalog.get("currentEffort"),
                'fastMode': {**catalog.get('fastMode', {}), 'allowed': view.get('provider') == catalog.get('fastMode', {}).get('provider', 'openai') and catalog.get('fastMode', {}).get('allowed') is True},
                **({'currentServiceTier': view['serviceTier']} if 'serviceTier' in view else {})}

    def _resolve_skills(self, session, skills):
        if not isinstance(skills, list) or len(skills) > 8 or not all(isinstance(s, str) for s in skills):
            raise ValueError("최대 8개 스킬 선택")
        if not skills:
            return []
        with session.condition:
            cwd = session.state.get("cwd") or str(self.codex_home)
        identifiers = sorted(set(skills))
        rows = (self.cli_sessions.validate_skills(session.id, identifiers)
                if session.origin in ('cli', 'ide') and session.runtime == 'cli'
                else self.catalog_reader.validate_skills(cwd, identifiers))
        by_id = {row["id"]: row for row in rows}
        selected = []
        for key in identifiers:
            skill = by_id.get(key)
            if not skill:
                raise ValueError("Skill 사용할 수 없습니다. 목록을 새로고침하세요.")
            selected.append({"id": key, "name": skill["name"], "path": skill["path"]})
        return selected

    @operation
    def archive(self, thread_id, archived, request_id, disconnect=False):
        if type(disconnect) is not bool or (disconnect and archived is not True):
            raise ValueError('잘못된 채팅 보관 설정')
        def read():
            if isinstance(self.store, RemoteStore):
                with self.store.lock:
                    self.store.cache.clear()
            metadata = self.store.get(thread_id)
            metadata['_archiveFlags'] = self.store.archive_flags(thread_id)
            return metadata
        def prepare(metadata):
            identifiers = [row['id'] for row in self.store.lifecycle_threads(root_id=thread_id)]
            if not (disconnect and metadata.get('origin') in ('cli', 'ide')):
                self.assert_desktop_idle(identifiers=identifiers, allow_missing_ipc=metadata.get('origin') in ('cli', 'ide'),
                                         allow_stopped_app=metadata.get('origin') == 'desktop')
            with self.submit_lock:
                ledgers = (self.submissions, self.goal_commands, self.message_actions)
                if any((key.split(':')[0] in identifiers or row.get('source') in identifiers or row.get('id') in identifiers) and row.get('status', row.get('state')) in
                       ('queued', 'unknown', 'pending', 'sent') for ledger in ledgers for key, row in ledger.items()):
                    raise ValueError("이 채팅에는 대기 중이거나 확인되지 않은 작업이 있습니다. 원래 클라이언트를 먼저 확인하세요.")
            if metadata.get('origin') in ('cli', 'ide'):
                def check_scope():
                    if set(identifiers) != {row['id'] for row in self.store.lifecycle_threads(root_id=thread_id)}:
                        raise ValueError("하위 세션 범위가 변경되었습니다. 보관 요청이 전송되지 않았습니다.")
                return self.cli_sessions.archive_call(thread_id, archived, identifiers,
                    **({'disconnect': True, 'check_scope': check_scope} if disconnect else {}))
            def call():
                if isinstance(self.store, RemoteStore):
                    source = source_text('features/sessions/create.py')
                    source += '\nimport shutil\nhome=Path(os.environ.get("CODEX_HOME", str(Path.home()/".codex")))\n'
                    source += 'runtime=shutil.which("codex") or str(Path.home()/".local/bin/codex")\n'
                    source += 'archive_thread(runtime, home, **' + payload({'thread_id': thread_id, 'archived': archived, 'identifiers': identifiers}) + ')\nprint(json.dumps({"ok":True}))\n'
                    ssh_read(self.store.alias, source, timeout=90)
                else:
                    archive_thread(self.catalog_reader.executable, self.codex_home, thread_id, archived, identifiers, **_runtime_scope(self.host))
            return call
        result = self.archive_commands.perform(thread_id, archived, request_id, read, prepare)
        return {**result, 'host': self.host}

    @operation
    def deletion(self, thread_id, request_id=None, expected=None, retry=None):
        uuid.UUID(thread_id)
        if isinstance(self.store, RemoteStore):
            raise ValueError('이 SSH 액세스는 영구 삭제를 지원하지 않습니다. 원래 클라이언트에서 작업하십시오.')
        read = lambda: deletion_scope(self.store, thread_id)
        if request_id is None:
            return self.delete_commands.preview(read, self.store.existing_ids)

        try:
            parent = (self.store.attached_parent(thread_id) or {}).get('id')
        except KeyError:
            parent = None  # A retry may only be reading an already confirmed receipt.

        def prepare(snapshot):
            identifiers = snapshot['scope']
            metadata = self.store.get(thread_id)
            with self.submit_lock:
                ledgers = (self.submissions, self.goal_commands, self.message_actions)
                if any((key.split(':')[0] in identifiers or row.get('source') in identifiers or row.get('id') in identifiers)
                       and row.get('status', row.get('state')) in ('queued', 'unknown', 'pending', 'sent')
                       for ledger in ledgers for key, row in ledger.items()):
                    raise ValueError('채팅이 대기 중이거나 확인 대기 중입니다. 먼저 처리하신 후 삭제해 주시기 바랍니다.')
            if metadata.get('origin') in ('cli', 'ide'):
                return self.cli_sessions.delete_call(snapshot, read)
            self.assert_desktop_idle(identifiers=identifiers, allow_stopped_app=True)
            def call():
                from bridge.features.sessions.deletion import DeleteNotSent
                try:
                    return self._desktop_metadata_operation(str(self.codex_home),
                        lambda request: delete_native(request, snapshot, read),
                        '삭제 결과를 확인해야 합니다. 원래 채팅을 확인하세요. 중복 제출은 되지 않습니다.')
                except CreationUnavailable as exc:
                    raise DeleteNotSent(str(exc)) from exc
            return call

        result = self.delete_commands.perform(thread_id, request_id, expected, read, self.store.existing_ids, prepare, retry=retry)
        if result.get('status') == 'confirmed':
            self._invalidate_attached_threads(parent)
        return {**result, 'host': self.host}

    @operation
    def pin(self, thread_id, pinned, client_id=None, revision=None):
        uuid.UUID(thread_id)
        return {**self.session_pins.set(thread_id, pinned, client_id, revision), 'host': self.host}

    @operation
    def rename(self, thread_id, title):
        uuid.UUID(thread_id)
        if not isinstance(title, str) or not title.strip() or len(title) > 120 or any(unicodedata.category(c) in ('Cc', 'Zl', 'Zp') for c in title):
            raise ValueError("채팅 이름은 줄 바꿈이나 제어 문자 없이 1~120자여야 합니다.")
        title = title.strip()
        self._require_desktop_feature(thread_id)
        session = self.session(thread_id, attach=False, background=True)
        with session.action_lock:
            if isinstance(self.store, RemoteStore):
                source = source_text('features/sessions/create.py')
                source += '\nimport shutil\nhome=Path(os.environ.get("CODEX_HOME", str(Path.home()/".codex")))\n'
                source += 'runtime=shutil.which("codex") or str(Path.home()/".local/bin/codex")\n'
                source += 'rename_thread(runtime, home, **' + payload({'thread_id': thread_id, 'title': title}) + ')\nprint(json.dumps({"ok":True}))\n'
                ssh_read(self.store.alias, source, timeout=90)
                with self.store.lock:
                    self.store.cache.clear()
            else:
                rename_thread(self.catalog_reader.executable, self.codex_home, thread_id, title, **_runtime_scope(self.host))
            with session.condition:
                session.saved_title = title
                for snapshot in (session.state, session.history_state, session.saved_view):
                    if snapshot is not None:
                        snapshot.update(chat_title_fields(title))
                        if 'name' in snapshot:
                            snapshot['name'] = title
                session.changed()
        return {'id': thread_id, 'host': self.host, 'title': title}

    @operation
    def organization(self, thread_id, change=None):
        from bridge.features.sessions.create import _runtime_operation
        uuid.UUID(thread_id)
        metadata = self.store.get(thread_id)
        session = self.session(thread_id, attach=False, background=True)
        def execute(change):
            if isinstance(self.store, RemoteStore):
                source = source_text('features/sessions/create.py') + '\n' + source_text('features/sessions/organization.py')
                source += '\nimport shutil\nhome=Path(os.environ.get("CODEX_HOME", str(Path.home()/".codex")))\n'
                source += 'runtime=shutil.which("codex") or str(Path.home()/".local/bin/codex")\n'
                arguments = payload({'identifier': thread_id, 'change': change, 'expected_cwd': metadata.get('cwd')})
                source += 'try:\n result=_runtime_operation(runtime,home,str(home),lambda request:organization(request,**' + arguments + '),failure_message="기본 분류 결과를 확인해야 합니다. 세션 목록을 새로고침하세요.")\nexcept (CreationError,ValueError) as error:\n result={"error":str(error),"notSent":isinstance(error,(OrganizationNotSent,CreationUnavailable))}\nprint(json.dumps(result))\n'
                result = ssh_read(self.store.alias, source, timeout=90)
                if result.get('error'):
                    raise (OrganizationNotSent if result.get('notSent') else ValueError)(result['error'])
                if change is not None:
                    with self.store.lock:
                        self.store.cache.clear()
            else:
                result = _runtime_operation(self.catalog_reader.executable, self.codex_home, str(self.codex_home),
                    lambda request: native_organization(request, thread_id, change, expected_cwd=metadata.get('cwd')),
                    failure_message="네이티브 조직 결과를 확인해야 합니다. 채팅 목록을 새로 고칩니다.", **_runtime_scope(self.host))
            return result
        with session.action_lock:
            result = execute(None) if change is None else self.organization_commands.perform(
                thread_id, change, lambda: execute(None), execute)
        return {**result, 'host': self.host}

    def _linux_permission_options(self, session):
        with session.condition:
            cwd = (session.state or {}).get('cwd') or str(self.codex_home)
            current = linux_permissions.current_mode(session.state)
        try:
            facts = self.catalog_reader.linux_permission_capabilities(cwd, linux_permissions.read_permission_facts)
        except Exception:
            facts = {}
        preferences = linux_permissions.desktop_permission_preferences(self.codex_home)
        return facts, linux_permissions.permission_options(facts, preferences, current)

    @operation
    def linux_permission_options(self, thread_id):
        session = self.session(thread_id, attach=False, background=True)
        if session.connected and session.runtime == 'cli':
            return self.cli_sessions.permission_options(thread_id)[1]
        if not linux_permissions.enabled(self.native_host):
            raise ValueError('이 호스트는 활성화되지 않았습니다. Linux 권한 확인')
        self.store.get(thread_id)
        # Picker inspection must not activate the desktop or change the owner.
        return self._linux_permission_options(session)[1]

    @operation
    def permissions(self, thread_id, preset, confirmed=False, *, expected_runtime=None):
        if preset not in ('ask', 'auto-review', 'full-access'):
            raise ValueError('잘못된 권한 설정')
        if expected_runtime is not None and expected_runtime not in ('cli', 'desktop'):
            raise ValueError('会话运行时无效')
        if preset == 'full-access' and confirmed is not True:
            raise ValueError('请确认完全访问权限')
        session = self._target(thread_id)
        if not self._access(session.origin, session)['canChangePermissions']:
            raise ValueError("지금은 이 채팅에 대한 권한을 변경할 수 없습니다.")
        with session.action_lock:
            if expected_runtime is not None and (not session.connected or session.runtime != expected_runtime):
                raise ValueError('会话运行时已变化，请重新打开权限面板')
            if session.runtime == 'cli':
                facts, options = self.cli_sessions.permission_options(thread_id)
                linux_permissions.require_permission(options, preset)
                settings = linux_permissions.permission_settings(preset, facts)
                with session.condition:
                    before = session.sequence
                self._call(session, 'thread-follower-update-thread-settings', {'threadSettings': settings})
                with session.condition:
                    applied = session.condition.wait_for(lambda:
                        session.sequence > before and
                        linux_permissions.current_mode(session.state) == preset, timeout=5)
                return {'applied': True, 'confirmed': applied, 'permissionMode':
                        linux_permissions.current_mode(session.state)}
            profile = ':danger-full-access' if preset == 'full-access' else ':workspace'
            settings = {'approvalPolicy': 'never' if preset == 'full-access' else 'on-request',
                        'approvalsReviewer': 'auto_review' if preset == 'auto-review' else 'user',
                        'permissions': profile, 'activePermissionProfile': {'id': profile, 'extends': None}}
            if linux_permissions.enabled(self.native_host):
                facts, options = self._linux_permission_options(session)
                linux_permissions.require_permission(options, preset)
                settings = linux_permissions.permission_settings(preset, facts)
                settings['activePermissionProfile'] = {'id': settings['permissions'], 'extends': None}
            # Desktop owner validates feature/policy support. Never silently fall back.
            result = self._call(session, 'thread-follower-update-thread-settings', {'threadSettings': settings})
            if not result.get('applied'):
                raise IPCError("데스크톱이 권한을 적용하지 않았습니다. 새로고침하고 다시 시도하세요.")
        with session.condition:
            confirmed = session.condition.wait_for(lambda: (linux_permissions.current_mode(session.state)
                if linux_permissions.enabled(self.native_host) else session.view().get('permissionMode')) == preset, timeout=5)
        return {'applied': True, 'confirmed': confirmed, 'permissionMode': preset}

    @operation
    def settings(self, thread_id, model, effort, *, fast_mode=None):
        if not valid_model_id(model):
            raise ValueError("模型 ID 格式不正确")
        if effort is not None and effort not in CODEX_EFFORTS:
            raise ValueError("请选择有效的推理强度")
        if fast_mode is not None and not isinstance(fast_mode, bool):
            raise ValueError('Fast 模式开关无效')
        session = self._target(thread_id)
        return self._apply_settings(session, model, effort, fast_mode=fast_mode)

    def _apply_settings(self, session, model, effort, *, fast_mode=None):
        # Callers already hold the host gate and resolved/activated this session.
        # Re-entering _target under action_lock reverses release's lock order.
        if not self._access(session.origin, session)['canChangeModel']:
            raise ValueError('此会话暂不能修改模型设置')
        with session.action_lock:
            # Recheck login/model/policy on the execution host before a speed change.
            catalog = self.catalog(session.id, refresh=fast_mode is not None, kind='models')
            known = next((m for m in catalog["models"] if m["id"] == model), None)
            if not supports_codex_effort(known, effort):
                raise ValueError("这个模型不支持所选推理强度")
            if effort is None and not supports_codex_effort(known, 'persistent'):
                with session.condition:
                    if _inherits_persistent(session.state or {}):
                        raise ValueError('请先选择思考强度')
            settings = {'model': model, **({'effort': effort} if effort is not None else {})}
            if fast_mode is not None:
                if not catalog.get('fastMode', {}).get('allowed') or not known or not known.get('fastTier'):
                    raise ValueError('当前账号、模型或工作区不支持 Fast 模式，请刷新模型设置')
                # null can inherit a default; "default" explicitly opts out of Fast.
                settings['serviceTier'] = known['fastTier'] if fast_mode else 'default'
            result = self._call(session, "thread-follower-update-thread-settings", {"threadSettings": settings})
        if not result.get("applied"):
            raise IPCError("Codex 未应用模型设置，请刷新后重试")
        with session.condition:
            confirmed = session.condition.wait_for(lambda: session.state.get("latestModel") == model and (effort is None or session.view().get("effort") == effort) and
                (fast_mode is None or (session.state.get('latestThreadSettings') or {}).get('serviceTier') == settings['serviceTier']), timeout=5)
        return {"applied": True, "confirmed": confirmed, "model": model, "effort": effort,
                **({'serviceTier': settings['serviceTier']} if fast_mode is not None else {})}

    def _goal_activation_ids(self, thread_id):
        """Stable request ids used by goal activation turns."""
        ids = set()
        for key, command in self.goal_commands.items():
            if not key.startswith(thread_id + ':') or command.get('action') not in ('create', 'resume'):
                continue
            response = command.get('response') or {}
            goal = normalize_goal_result(response.get('result'))
            if response.get('confirmed') and goal:
                ids.add(goal_activation(thread_id, goal, command['action'], transition_id=response.get('transitionId'))[0])
        return ids

    def _cancel_goal_activation_queues(self, thread_id):
        """Cancel queued start turns after their goal command is confirmed cancelled."""
        ids = self._goal_activation_ids(thread_id)
        changed = False
        with self.submit_lock:
            for activation_id in ids:
                key = thread_id + ':' + activation_id
                entry = self.submissions.get(key)
                if entry and entry.get('status') == 'queued':
                    entry['status'] = 'cancelled'
                    changed = True
            if changed:
                self._save_ledger()
        if changed:
            session = self.live.get(thread_id)
            if session:
                with session.condition:
                    session.changed()

    def _send_goal_activation(self, session, response, action, ui_locale=None):
        """Serially start a turn after authoritative state proves the goal."""
        if not response.get("confirmed") or response.get("status") not in ("active",):
            return None
        goal = normalize_goal_result(response.get("result"))
        if not goal:
            return None
        # Prefer the authoritative row when the RPC result omits a stable goal id.
        goal = normalize_goal(self._native_goal_state(session.id, strict=True))
        if goal is None:
            return None
        ui_locale = normalize_ui_locale(response.get("uiLocale") or ui_locale)
        if goal.get('status') != 'active' or goal_identity(goal) != goal_identity(normalize_goal_result(response.get('result'))):
            return None
        if response.get('duplicate') and not response.get('transitionId'):
            return None
        activation_id, text = goal_activation(session.id, goal, action, ui_locale, response.get('transitionId'))
        with session.condition:
            active = (session.state or {}).get("threadRuntimeStatus", {}).get("type") == "active"
        try:
            activation = self.send(session.id, text, activation_id, "queue" if active else "send",
                                   work_mode="default",
                                   activation={"action": action, "objective": goal["objective"],
                                               "uiLocale": ui_locale, "goal": goal_identity(goal)})
        except Exception as exc:
            raise IPCError(f"대상 상태가 확인되었지만 시작 메시지를 보내지 못했습니다.：{exc}") from exc
        if activation.get("status") not in ("accepted", "queued"):
            raise IPCError("대상 상태는 확인되었으나 시작 메시지 결과는 아직 확인되지 않았습니다. 자동으로 재전송하지 마십시오.")
        return {"id": activation_id, "status": activation["status"]}

    def _goal_call(self, method, *args):
        """Use the owner when available, otherwise the isolated sidecar."""
        session = self.live.get(args[0]) if args else None
        if session and session.runtime == 'cli':
            return getattr(self.cli_sessions, method)(*args)
        if self.owner_goal is not None:
            # A configured owner transport is authoritative. Never silently
            # fall back after the owner path was selected: that could create a
            # second writer and reintroduce split-brain state.
            return getattr(self.owner_goal, method)(*args)
        last = None
        for attempt in range(2 if method == 'get_goal' else 1):
            try:
                return getattr(self.goal, method)(*args)
            except GoalUnavailable as exc:
                last = exc
                self.goal.close()
                if method == 'get_goal' and attempt == 0 and not self.closed.is_set():
                    self.closed.wait(.25)
                    continue
                raise
        raise last

    @operation
    def _goal_control(self, thread_id, request_id, action, *, status=None, objective=None, ui_locale=None, expected=None):
        uuid.UUID(request_id)
        session = self.session(thread_id, attach=False, background=True)
        if not self.local and not (session.origin in ('cli', 'ide') and session.connected and session.runtime == 'cli'):
            raise ValueError("SSH 호스트에서는 목표 모드를 아직 사용할 수 없습니다.")
        if session.origin not in ('cli', 'ide') and self.goal is None:
            raise ValueError("SSH 호스트에서는 목표 모드를 아직 사용할 수 없습니다.")
        if session.origin in ('cli', 'ide') and not session.connected:
            raise ValueError("목표를 변경하기 전에 이 채팅을 계속하세요.")
        if session.origin in ('cli', 'ide') and not self._session_goal_available(session):
            raise ValueError('当前 Codex 会话暂不支持目标模式')
        # Match the queue dispatcher lock order and serialize state + activation.
        with session.action_lock, self.goal_lock:
            prior = self.goal_commands.get(thread_id + ':' + request_id)
            native = self._native_goal_state(thread_id, strict=True)
            if objective is None:
                objective = (prior or {}).get('objective', (native or {}).get('objective', ''))
            response = self._goal_command(session, thread_id, request_id, action,
                objective=objective, status=status, ui_locale=ui_locale, expected=expected)
            if response.get('confirmed') and action in ('pause', 'cancel', 'edit'):
                self._cancel_goal_activation_queues(thread_id)
                if self.accounts is not None:
                    turns = ordered_turns(session.state or {})
                    if turns:
                        self.accounts.monitor.continuation.note_manual_stop(thread_id, turns[-1].get('turnId'))
            if action == 'resume':
                response['activation'] = self._send_goal_activation(session, response, action)
            with session.condition:
                session.changed()
            return response

    def set_goal_status(self, thread_id, status, request_id, ui_locale=None, expected=None):
        if status not in ('active', 'paused'):
            raise ValueError('대상 상태가 잘못되었습니다.')
        return self._goal_control(thread_id, request_id, 'pause' if status == 'paused' else 'resume',
                                  status=status, ui_locale=ui_locale, expected=expected)

    def cancel_goal(self, thread_id, request_id, expected=None):
        return self._goal_control(thread_id, request_id, 'cancel', expected=expected)

    def edit_goal(self, thread_id, objective, request_id, expected=None):
        if not isinstance(objective, str) or not 0 < len(objective.strip()) <= 4000:
            raise ValueError("목표를 1~4,000자로 입력하세요.")
        return self._goal_control(thread_id, request_id, 'edit', objective=objective, expected=expected)

    def _management_identity(self, thread_id, refresh=False):
        with self.lock:
            session = self.live.get(thread_id)
        if session is None:
            return ''
        with session.condition:
            provider = (session.state or {}).get('modelProvider') or session.saved_provider
        if not provider:
            return ''
        if self.local:
            return self._draft_account_identity({'provider': provider})
        alias = self.cli_sessions.alias
        home = str(self.cli_sessions.remote_home) if self.cli_sessions.remote_home else None
        with self._draft_remote_lock:
            cached = self._draft_remote_cache.get((self.host, alias, home, provider))
            fresh = cached and time.monotonic() - cached[0] < 30
            identity = cached[1] if fresh else ''
        if refresh and not fresh:
            # Probe only account files, never native history or attachment.
            self._draft_account_identity({'provider': provider})
        return identity

    def _account_submissions(self, thread_id, account):
        prefix = thread_id + ':'
        return [(key, entry) for key, entry in self.submissions.items()
                if key.startswith(prefix) and entry.get('queueAccount', entry.get('deliveryAccount', account)) == account]

    @contextmanager
    def _thread_source(self, session, *, write=False):
        with session.condition:
            if not session.connected or session.runtime not in ('cli', 'desktop'):
                raise AppServerUnavailable('Original session is unavailable.')
            runtime = session.runtime
        with self._agent_connection({'rootOrigin': runtime, 'rootId': session.id}, write=write) as connection:
            yield connection

    @operation
    def thread_history_search(self, thread_id, body):
        return history_search.search(self, thread_id, body)

    @operation
    def original_queue(self, thread_id, account):
        uuid.UUID(thread_id)
        with self.lock:
            session = self.live.get(thread_id)
        if not session or not account or self._management_identity(thread_id, refresh=True) != account:
            raise ValueError('계정 연결이 변경되었습니다. 채팅을 새로 고치고 다시 시도하세요.')
        try:
            with self._thread_source(session) as (request, generation):
                rows = history_search.queue_page(request, thread_id)
        except (AppServerError, IPCError, ValueError, OSError):
            return {'available':False, 'rows':[]}
        if self._management_identity(thread_id) != account:
            raise ValueError('계정 연결이 변경되었습니다. 채팅을 새로 고치고 다시 시도하세요.')
        changed = False
        with self.submit_lock:
            for row in rows:
                receipt = self.submissions.get(thread_id + ':' + str(row['clientId']))
                if (receipt and receipt.get('queueOwner') == 'native' and receipt.get('status') == 'unknown'
                        and receipt.get('nativeGeneration') == generation and receipt.get('nativeAccount') == account):
                    receipt.update(status='accepted', nativeQueueId=row['id'])
                    changed = True
            if changed:
                self._save_ledger()
        if changed:
            with session.condition:
                session.changed()
        return {'available':True, 'rows':rows}

    def message_management(self, thread_id, receipt_ids=()):
        uuid.UUID(thread_id)
        identity = self._management_identity(thread_id, refresh=True)
        with self.goal_lock, self.submit_lock:
            rows = [(k.split(':', 1)[1], copy.deepcopy(v)) for k, v in self._account_submissions(thread_id, identity)]
            result = management_snapshot(rows, receipt_ids, self._goal_activation_ids(thread_id), scope=[self.host, thread_id, identity])
            for receipt in result['receipts']:
                command = self.goal_commands.get(thread_id + ':' + receipt['id'])
                if command and command.get('action') == 'create':
                    state = command.get('state')
                    receipt['status'] = 'accepted' if state == 'confirmed' else 'failed' if state == 'failed' else 'unknown'
        result['draftAccountIdentity'] = identity
        result['identityPending'] = not identity and (bool(getattr(self, '_draft_remote_pending', ())) or
                                                    (self.host != 'local' and bool(self._management_identity(thread_id))))
        if self.host == 'local' and identity:
            with self.lock:
                session = self.live.get(thread_id)
            if session is not None:
                with session.condition:
                    native_desktop = session.origin_verified and session.origin == 'desktop'
                if native_desktop:
                    queue = read_native_queue(self.codex_home, thread_id)
                    # An account change during the read invalidates this projection.
                    current = self._management_identity(thread_id)
                    if current != identity:
                        result.update(draftAccountIdentity=current,
                                      capabilities=dict.fromkeys(result['capabilities'], False))
                        return result
                    result['nativeQueue'] = queue
        if not identity:
            result['capabilities'] = dict.fromkeys(result['capabilities'], False)
        return result

    def _delivery_identity(self, session, *, fresh=False):
        if not fresh or self.local:
            return self._management_identity(session.id, refresh=not fresh)
        with session.condition:
            provider = (session.state or {}).get('modelProvider') or session.saved_provider
        alias = self.cli_sessions.alias
        if not provider or not alias:
            return ''
        home = str(self.cli_sessions.remote_home) if self.cli_sessions.remote_home else None
        return self._probe_remote_draft_identity((self.host, alias, home, provider), alias, home, provider)

    def _delivery_status(self, thread_id, submission_id, account, intent=None):
        with self.goal_lock, self.submit_lock:
            return self._delivery_status_locked(thread_id, submission_id, account, intent)

    def _delivery_status_locked(self, thread_id, submission_id, account, intent):
        # Callers hold goal_lock and submit_lock across the check and any receipt change.
        key = thread_id + ':' + submission_id
        existing = self.submissions.get(key)
        if key in self.goal_commands or existing and existing.get('deliveryAccount') != account:
            return 'unknown'
        if existing:
            require_intent(existing.get('deliveryFingerprint'), intent)
        return (existing.get('status') or 'unknown') if existing else 'notFound'

    def _delivery_admission(self, session, *, fresh=False):
        metadata = self.store.get(session.id)
        identity = self._delivery_identity(session, fresh=fresh)
        with session.condition:
            access = self._access(session.origin, session)
            state = session.state or {}
            turns = ordered_turns(state)
            ready = bool(session.connected and session.owner and access['canSend'] and not access['readOnly']
                         and session.queue_idle() and not session.pending_requests())
        with self.submit_lock:
            entries = ((key.rsplit(':', 1)[1], row) for key, row in self.submissions.items()
                       if key.startswith(session.id + ':'))
            ready = ready and not outbox_waiting(entries, turns, identity)
        return identity, not metadata.get('archived') and ready, bool(metadata.get('archived'))

    def offline_delivery(self, thread_id, submission_id, account, body=None):
        session = self.session(thread_id, attach=False, background=True)
        if body is None:
            current, ready, archived = self._delivery_admission(session)
            # Before a fresh owner snapshot, old indexes may not have the saved
            # provider. A passive follow can establish it without opening a chat.
            if (not archived and current in ('', account) and not session.connected
                    and session.origin in ('desktop', 'ide')):
                self._refresh_async(session)
            if current == account and not ready:
                # 채팅 화면을 열지 않아도 저장된 원본으로 전송 영수증을 확인한다.
                self._reconcile_submissions(session)
                self._refresh_saved_async(session, receipts=True)
            status = self._delivery_status(thread_id, submission_id, account) if current == account else 'notFound'
            return delivery_proof(current, account, ready=ready, status=status)
        current, ready, archived = self._delivery_admission(session)
        intent = delivery_fingerprint(body)
        if current == account:
            status = self._delivery_status(thread_id, submission_id, account, intent)
            if status != 'notFound':
                return {'status': status, 'duplicate': True, 'id': submission_id}
        admit_delivery(current, account, ready, archived)
        try:
            if body.get('plugins'):
                raise DeliveryBlocked('此会话离线发送不支持插件')
            return self.send(thread_id, body['text'], submission_id, skills=body.get('skills', []),
                             work_mode=body.get('workMode'), attachments=body.get('attachments'),
                             references=body.get('references'), ui_locale=body.get('uiLocale'),
                             _delivery_account=account, _delivery_intent=intent)
        except (DispatchInputUnavailable, DeliveryBlocked) as exc:
            before_dispatch = isinstance(exc, DispatchInputUnavailable)
            if before_dispatch or exc.code == 'offline_delivery_rejected':
                # A negative receipt survives a lost response. Never overwrite a
                # concurrent send. Only our final input check precedes every native write.
                with session.action_lock, self.goal_lock, self.submit_lock:
                    status = self._delivery_status_locked(thread_id, submission_id, account, intent)
                    key = thread_id + ':' + submission_id
                    previous = self.submissions.get(key)
                    if (before_dispatch and status == 'unknown' and previous and key not in self.goal_commands
                            and previous.get('deliveryAccount') == account and previous.get('deliveryFingerprint') == intent):
                        rejected = {**previous, 'status': 'rejected'}
                    elif status == 'notFound':
                        rejected = {'text': body['text'], 'mode': 'send', 'status': 'rejected',
                                    'at': time.time(), 'deliveryAccount': account, 'deliveryFingerprint': intent}
                    else:
                        return {'status': status, 'duplicate': True, 'id': submission_id}
                    self.submissions[key] = rejected
                    try:
                        self._save_ledger()
                    except OSError:
                        if previous is None:
                            del self.submissions[key]
                        else:
                            self.submissions[key] = previous
                        raise
            if before_dispatch:
                raise DeliveryBlocked(str(exc)) from exc
            raise

    @operation
    def manage_messages(self, thread_id, body):
        uuid.UUID(thread_id)
        # Do not load history or attach merely to edit the durable queue.
        with self.lock:
            session = self.live.setdefault(thread_id, LiveSession(thread_id, question_skips=self.question_skips))
        with session.action_lock, self.goal_lock, self.submit_lock:
            identity = self._management_identity(thread_id)
            if not identity or body.get('expectedAccount') != identity:
                raise ValueError("계정 연결이 변경되었습니다. 채팅을 새로 고치고 다시 시도하세요.")
            body = {k: v for k, v in body.items() if k != 'expectedAccount'}
            matching = self._account_submissions(thread_id, identity)
            rows = [(k.split(':', 1)[1], copy.deepcopy(v)) for k, v in matching]
            updated, result = management_mutate(rows, body, self._goal_activation_ids(thread_id), scope=[self.host, thread_id, identity])
            keys = {k for k, _ in matching}
            values = iter((thread_id + ':' + k, v) for k, v in updated)
            previous = self.submissions
            self.submissions = dict(next(values) if k in keys else (k, v) for k, v in previous.items())
            try:
                self._save_ledger()
            except Exception:
                self.submissions = previous
                raise
            result.update(management_snapshot(updated, hidden=self._goal_activation_ids(thread_id), scope=[self.host, thread_id, identity]))
            result['draftAccountIdentity'] = identity
        with session.condition:
            session.changed()
        return result

    @operation
    def send_queued_now(self, thread_id, submission_id, version, expected_account):
        """대기 항목의 ID를 유지해 현재 턴에 조종하거나 대기 중인 턴을 바로 시작한다."""
        uuid.UUID(thread_id); uuid.UUID(submission_id)
        self._management_identity(thread_id, refresh=True)
        with self.lock:
            current = self.live.get(thread_id)
        target_options = {'defer_cli_account': True} if current and current.runtime == 'cli' and current.connected else {}
        session = self._target(thread_id, **target_options)
        key = thread_id + ':' + submission_id
        with session.action_lock:
            if not expected_account or self._management_identity(thread_id) != expected_account:
                raise ValueError('계정 연결이 변경되었습니다. 채팅을 새로 고치고 다시 시도하세요.')
            with self.goal_lock, self.submit_lock:
                prior = self.submissions.get(key)
                if prior is None or prior.get('queueAccount', expected_account) != expected_account:
                    raise ValueError('이 메시지는 더 이상 대기열에 없습니다.')
                if prior['status'] != 'queued':
                    return {'id': submission_id, 'status': prior['status'], 'duplicate': True}
                if prior.get('goalActivation') or submission_id in self._goal_activation_ids(thread_id):
                    raise ValueError('목표 시작 메시지는 지금 보내기로 전환할 수 없습니다.')
                if not isinstance(version, str) or queue_version(submission_id, prior) != version:
                    raise ValueError('대기 메시지가 변경되었습니다. 새로고침하고 다시 시도하세요.')
                entry = copy.deepcopy(prior)
            if self._settle_scope_queued(session, key):
                return {'id': submission_id, 'status': 'cancelled'}
            if session.runtime == 'cli':
                self._verify_cli_submission_account(session)
            with session.condition:
                active = (session.state or {}).get('threadRuntimeStatus', {}).get('type') == 'active'
                if not active and not session.queue_idle():
                    raise QueueDispatchDeferred('작업 상태를 확인하고 있습니다. 메시지는 대기열에 남아 있습니다.')
                if not active and entry.get('workMode') is not None and not (session.state.get('latestModel') or
                        (session.state.get('latestCollaborationMode') or {}).get('settings', {}).get('model')):
                    raise ValueError('모델 설정을 사용할 수 없습니다. 먼저 다시 연결하세요.')
            if active and session.runtime == 'cli' and (entry.get('attachments') or entry.get('references')):
                raise ValueError('이 CLI 연결에서는 첨부 메시지를 실행 중인 작업에 바로 추가할 수 없습니다.')
            dispatch = {**entry, 'mode': 'steer' if active else 'send', 'queueAccount': expected_account}
            if active:
                dispatch['workMode'] = None
            # 자동 대기열 처리와 같은 action_lock을 잡고, I/O 전에 불확정 상태를 영속화한다.
            # 원래 전송 필드는 보존하므로 예전 요청의 재조회도 같은 ID로 수렴한다.
            with self.submit_lock:
                prior = self.submissions.get(key)
                if prior is None or prior['status'] != 'queued' or queue_version(submission_id, prior) != version:
                    raise ValueError('대기 메시지가 변경되었습니다. 새로고침하고 다시 시도하세요.')
                self.submissions[key] = {**prior, 'status': 'unknown'}
                try:
                    self._save_ledger()
                except Exception:
                    self.submissions[key] = prior
                    raise
            try:
                return self._dispatch(session, key, dispatch)
            except DispatchInputUnavailable as exc:
                self._restore_queued(key, input_error=str(exc))
                raise
            except QueueDispatchDeferred:
                self._restore_queued(key)
                raise
            finally:
                with session.condition:
                    session.changed()

    def cancel_queued(self, thread_id, submission_id):
        uuid.UUID(submission_id)
        with self.submit_lock:
            paused = bool((self.submissions.get(thread_id + ':' + submission_id) or {}).get('cliRelease'))
        if paused:
            with self.lock:
                session = self.live.setdefault(thread_id, LiveSession(thread_id, question_skips=self.question_skips))
        else:
            session = self.session(thread_id, attach=False)
        with session.action_lock:
            with self.submit_lock:
                key = thread_id + ":" + submission_id
                prior = self.submissions.get(key)
                if not prior or prior["status"] != "queued":
                    raise ValueError("이 메시지는 대기열에서 나갔습니다. 대화를 확인하세요.")
                prior["status"] = "cancelled"
                self._save_ledger()
            with session.condition:
                session.changed()
        return {"status": "cancelled"}

    @operation
    def ignore_submission(self, thread_id, submission_id):
        uuid.UUID(thread_id)
        uuid.UUID(submission_id)
        with self.lock:
            session = self.live.get(thread_id)
        with session.action_lock if session else nullcontext():
            with self.submit_lock:
                entry = self.submissions.get(thread_id + ':' + submission_id)
                if not entry or entry['status'] not in ('unknown', 'ignored'):
                    raise ValueError("확인되지 않은 전송 기록만 무시할 수 있습니다.")
                entry['status'] = 'ignored'
                self._save_ledger()
            if session:
                with session.condition:
                    session.changed()
        return {'status': 'ignored', 'id': submission_id}

    @operation
    def continue_after_quota(self, thread_id, expected, submission_id, account_stamp, account_key, generation=None,
                             *, before_write=None):
        uuid.UUID(submission_id)
        try:
            session = self._target(thread_id)
        except Exception as exc:
            raise QuotaDeferred('原会话连接暂不可用，尚未发送') from exc
        with session.action_lock:
            try:
                if self.store.get(thread_id).get('archived'):
                    raise QuotaDeferred('聊天已归档，取消自动继续', cancel=True)
                def validate(state, owner):
                    if quota_candidate(session, state=state, owner=owner) != expected:
                        raise QuotaDeferred('原生任务已变化，取消自动继续', cancel=True)
                self.assert_desktop_idle(timeout=8, identifiers=[thread_id], validate_state=validate, allow_quota_error=True)
                account = self.account.read(refresh=True)
                windows = quota_windows(account)
                if account.get('accountKey') != account_key:
                    raise QuotaDeferred('账号已变化，取消自动继续', cancel=True)
                if not windows or any(v <= 0 for v in windows.values()):
                    raise QuotaDeferred('个人额度尚未确认可用，尚未发送')
                with session.condition:
                    if (quota_candidate(session) != expected or
                            self.accounts.monitor.continuation.is_manually_stopped(thread_id, expected['turnId']) or
                            thread_id in self.accounts.monitor.continuation.excluded or
                            not self.accounts.monitor.preferences.get('autoContinue') or
                            generation is not None and self.accounts.monitor.continuation.generation != generation or
                            scope_stamp(self.accounts) != account_stamp):
                        raise QuotaDeferred('额度自动继续的账号、开关或任务已变化', cancel=True)
                native = None
                if expected.get('goal'):
                    native = self._native_goal_state(thread_id, strict=True)
                    if not native or native['status'] != 'usageLimited' or goal_identity(native) != goal_identity(expected['goal']):
                        raise QuotaDeferred('原生目标已变化', cancel=True)
            except QuotaDeferred:
                raise
            except Exception as exc:
                raise QuotaDeferred('发送前核验暂不可用，尚未发送') from exc
            # Commit the durable no-replay marker only after the read-only preflight.
            if before_write:
                before_write()
            if native:
                return self.set_goal_status(thread_id, 'active', submission_id, expected=native)
            key = thread_id + ':' + submission_id
            with self.submit_lock:
                if key in self.submissions:
                    return {'status': self.submissions[key]['status'], 'duplicate': True}
                entry = {'text': CONTINUE_TEXT, 'mode': 'send', 'skills': [], 'status': 'unknown', 'at': time.time()}
                self.submissions[key] = entry
                self._save_ledger()
            return self._dispatch(session, key, entry)

    @operation
    def send(self, thread_id, text, submission_id, mode="send", skills=None, *, work_mode=None,
             plan_response=None, attachments=None, references=None, ui_locale=None, activation=None,
             _async_response=None, _delivery_account=None, _delivery_intent=None):
        uuid.UUID(submission_id)
        identifiers = [] if attachments is None else attachments
        references = [] if references is None else references
        try:
            files = self.uploads.resolve(thread_id, identifiers)
            if references:
                files += self.workspace(thread_id, 'references', {'references': references})
            elif not isinstance(references, list):
                raise ValueError('项目文件引用无效，请重新选择')
            if len(files) > 10:
                raise ValueError('每条消息最多添加 10 个不同附件')
            if not isinstance(text, str) or (not text.strip() and not files) or len(text) > 100000:
                raise ValueError("请输入 1–100000 字的消息")
        except (OSError, RemoteUnavailable, ValueError) as exc:
            message = str(exc) if isinstance(exc, ValueError) else ATTACHMENT_UNAVAILABLE
            if _delivery_account is not None:
                raise DeliveryBlocked(message) from exc
            # A file disappearing on a retry says nothing about the earlier write.
            with self.submit_lock:
                if thread_id + ':' + submission_id not in self.submissions:
                    raise SubmissionRejected(message) from exc
            raise
        if mode not in ("send", "steer", "queue"):
            raise ValueError("알 수 없는 배송 방법")
        if work_mode not in (None, "default", "plan", "goal"):
            raise ValueError("알 수 없는 작업 모드")
        if mode == "steer" and work_mode is not None:
            raise ValueError("현재 방향을 조종하는 동안 모드를 변경할 수 없습니다.")
        if work_mode == "goal" and (mode != "send" or not text.strip() or len(text) > 4000):
            raise ValueError("최대 4,000자를 사용하여 현재 턴이 끝난 직후 목표를 보냅니다.")
        with self.lock:
            current = self.live.get(thread_id)
        target_options = {'defer_cli_account': True} if current and current.runtime == 'cli' and current.connected else {}
        if work_mode == "goal":
            if identifiers or references:
                raise ValueError("목표 모드는 아직 첨부 파일을 지원하지 않습니다.")
            if skills:
                raise ValueError("목표 모드는 일반 텍스트 목표만 허용합니다.")
            if not self.local:
                session = self.session(thread_id, attach=False, background=True)
                if not (session.origin in ('cli', 'ide') and session.connected and session.runtime == 'cli'):
                    raise ValueError("SSH 호스트에서는 목표 모드를 아직 사용할 수 없습니다.")
            session = self._target(thread_id, **target_options)
            if not self.local and not (session.origin in ('cli', 'ide') and session.connected and session.runtime == 'cli'):
                raise ValueError("SSH 호스트에서는 목표 모드를 아직 사용할 수 없습니다.")
            if session.origin not in ('cli', 'ide') and self.goal is None:
                raise ValueError("SSH 호스트에서는 목표 모드를 아직 사용할 수 없습니다.")
            if session.origin in ('cli', 'ide') and not self._session_goal_available(session):
                raise ValueError('当前 Codex 会话暂不支持目标模式')
            with session.action_lock, self.goal_lock:
                if session.runtime == 'cli':
                    self._verify_cli_submission_account(session)
                response = self._goal_command(session, thread_id, submission_id, "create", objective=text,
                                              ui_locale=ui_locale or activation.get("uiLocale") if activation else ui_locale)
                result = {"status": "unknown" if response.get("status") == "unknown" else "accepted",
                          "confirmed": bool(response.get("confirmed")), "duplicate": bool(response.get("duplicate")),
                          "id": submission_id, "result": response.get("result")}
                result["activation"] = self._send_goal_activation(
                    session, response, "create", ui_locale or activation.get("uiLocale") if activation else ui_locale)
                return result
        if _delivery_account is not None:
            session = self.session(thread_id, attach=False, background=True)
        else:
            session = self._target(thread_id, **target_options)
        access = self._access(session.origin, session)
        try:
            if work_mode is not None and not access['canUseModes']:
                raise ValueError('此会话暂不能切换工作模式')
            if skills and not access['canSelectSkills']:
                raise ValueError('此会话暂不能选择 Skill')
            selected = self._resolve_skills(session, [] if skills is None else skills)
        except ValueError as exc:
            if _delivery_account is not None:
                raise DeliveryBlocked(str(exc)) from exc
            raise
        key = thread_id + ":" + submission_id
        with session.action_lock:
            if _async_response is not None:
                receipt = self._async_reply_receipt(thread_id, *_async_response)
                if receipt:
                    return receipt
            if _delivery_account is not None:
                current, ready, archived = self._delivery_admission(session, fresh=True)
                if current == _delivery_account:
                    status = self._delivery_status(thread_id, submission_id, _delivery_account, _delivery_intent)
                    if status != 'notFound':
                        return {'status': status, 'duplicate': True, 'id': submission_id}
                admit_delivery(current, _delivery_account, ready, archived)
            with self.submit_lock:
                prior = self.submissions.get(key)
                if prior:
                    if (prior["text"] != text or prior["mode"] != mode or prior.get("skills", []) != selected or
                            prior.get("workMode") != work_mode or prior.get("planResponse") != plan_response or prior.get('attachments', []) != identifiers or
                            prior.get('references', []) != references or
                            prior.get("goalActivation") != activation):
                        raise ValueError("ID 메시지는 다른 콘텐츠에 재사용할 수 없습니다.")
                    return {"status": prior["status"], "duplicate": True, "id": submission_id}
            with session.condition:
                if _async_response is not None:
                    request_id, response = _async_response
                    pending = next((r for r in session.pending_requests()
                                    if r['id'] == request_id and r['method'] == 'bridge/requestUserInputAsync'), None)
                    if not pending or self._async_reply_text(pending, response) != text:
                        raise ValueError('이 요청은 처리되었거나 만료되었습니다.')
                active = (session.state or {}).get("threadRuntimeStatus", {}).get("type") == "active"
                if _delivery_account is not None:
                    turns = ordered_turns(session.state or {})
                    before_turn = delivery_turn_id(turns[-1]) if turns else None
                if mode == "send" and (active or session.queue_started_turn and not session.queue_idle()):
                    if _delivery_account is not None:
                        raise DeliveryBlocked('Codex 正在执行，请稍后投递', wait=True)
                    raise SubmissionRejected("Codex 正在执行。请选择「排队发送」或「补充当前任务」。")
                if not active and mode == "steer":
                    raise SubmissionRejected("현재 작업이 종료되었습니다. 일반 전송을 이용해주세요")
                if work_mode is not None and not (session.state.get("latestModel") or
                        (session.state.get("latestCollaborationMode") or {}).get("settings", {}).get("model")):
                    if _delivery_account is not None:
                        raise DeliveryBlocked('尚未取得模型设置，请重新连接后再切换模式', wait=True)
                    raise ValueError("尚未取得模型设置，请重新连接后再切换模式")
                if plan_response is not None:
                    pending = next((r for r in session.state.get("requests", [])
                                    if r.get("id") == plan_response["requestId"] and r.get("method") == "item/plan/requestImplementation"), None)
                    if pending is None:
                        raise ValueError("이 계획은 처리되었거나 만료되었습니다. 최신 계획을 보려면 새로고침하세요.")
                    if plan_response["action"] == "implement":
                        if text != "Implement the following plan:\n\n" + pending.get("params", {}).get("planContent", ""):
                            raise ValueError("계획이 변경되었습니다. 다시 시도하기 전에 새로고침하세요.")
            if session.runtime == 'cli' and _async_response is None:
                self._verify_cli_submission_account(session)
            queue_account = self._management_identity(thread_id, refresh=True) if mode == 'queue' else ''
            admission = None
            if self.cli_scope.target is not None and session.runtime == 'cli' and _async_response is None:
                with self.cli_sessions.lock:
                    admission = (self.cli_sessions.client.process,
                                 self.cli_sessions.metadata.get(thread_id, {}).get('connectionToken'))
            with self.submit_lock:
                if admission is not None:
                    # Force records draining before acquiring this same lock to
                    # cancel accepted queues. No target I/O belongs in this gate.
                    record = self._cli_recovery_record()
                    with self.cli_sessions.lock:
                        process, token = admission
                        current_token = self.cli_sessions.metadata.get(thread_id, {}).get('connectionToken')
                        current = (process is not None and token and process is self.cli_sessions.client.process
                                   and process is self.cli_sessions.joined.get(thread_id) and token == current_token)
                    if (not current or record.get('targetGeneration') and (
                            record.get('phase') in ('waiting', 'draining') or
                            record.get('phase') == 'released' and token in record.get('connections', ()))):
                        raise IPCError('목표 CLI 해제 의도가 있거나 연결이 변경되었습니다. 전송하기 전에 명시적으로 다시 연결하십시오. 메시지가 대기열에 포함되지 않습니다.。')
                entry = {"text": text, "mode": mode, "skills": selected, "status": "queued" if mode == "queue" else "unknown", "at": time.time()}
                if queue_account:
                    entry['queueAccount'] = queue_account
                if _delivery_account is not None:
                    entry['deliveryAccount'] = _delivery_account
                    entry['deliveryFingerprint'] = _delivery_intent
                    entry['deliveryBeforeTurn'] = before_turn
                if self.cli_scope.target is not None:
                    entry.update(origin=session.origin, runtime=session.runtime)
                    if session.runtime == 'cli' and self.cli_sessions.remote_home:
                        cached = self.cli_scope.target.control.cached()
                        entry['cliHome'] = cached['generation']['home'] if cached else str(self.cli_sessions.remote_home)
                        entry['cliHomeVerified'] = bool(cached)
                if identifiers:
                    entry['attachments'] = identifiers
                if references:
                    entry['references'] = references
                if files:
                    entry['attachmentNames'] = [f['name'] for f in files]
                if work_mode is not None:
                    entry["workMode"] = work_mode
                if plan_response is not None:
                    entry["planResponse"] = plan_response
                if _async_response is not None:
                    entry['asyncRequestId'] = _async_response[0]
                if activation:
                    entry["goalActivation"] = activation
                self.submissions[key] = entry
                try:
                    self._save_ledger()
                except Exception as exc:
                    # No dispatch has started. In particular the queue worker
                    # must not pick up a submission that failed to persist.
                    del self.submissions[key]
                    if isinstance(exc, OSError):
                        if _delivery_account is not None:
                            raise DeliveryBlocked('本地保存失败', wait=True) from exc
                        raise SubmissionRejected('本地保存失败') from exc
                    raise
            with session.condition:
                session.changed()
            if mode == "queue":
                return {"status": "queued", "id": submission_id}
            try:
                return self._dispatch(session, key, entry)
            except DispatchInputUnavailable as exc:
                if _delivery_account is not None:
                    raise  # offline_delivery stores its own negative receipt
                with self.submit_lock:
                    if self.submissions.get(key) is not entry or entry['status'] != 'unknown':
                        raise
                    del self.submissions[key]
                    try:
                        self._save_ledger()
                    except Exception:
                        self.submissions[key] = entry
                        raise
                with session.condition:
                    session.changed()
                raise SubmissionRejected(str(exc)) from exc

    @operation
    def _send_queued(self, session, key, entry):
        with session.action_lock:
            if self._settle_scope_queued(session, key):
                return
            with session.condition:
                if not session.queue_idle():
                    return
            account = self._management_identity(session.id, refresh=True) if entry.get('queueAccount') else ''
            with self.goal_lock:
                with self.submit_lock:
                    queued = [(k, v) for k, v in self._account_submissions(session.id, account)
                              if v.get('status') == 'queued' and not v.get('cliRelease') and not v.get('queueInputError')]
                    if not queued or queued[0][0] != key:
                        return
                    entry = copy.deepcopy(queued[0][1])
                    activation = entry.get("goalActivation")
                    cancelled = False
                    if activation:
                        goal = self._native_goal_state(session.id, strict=True)
                        objective = (activation.get("objective") or "").strip()
                        goal_objective = (goal or {}).get("objective", "").strip()
                        if goal is None or goal.get("status") != "active" or goal_objective != objective or (activation.get("goal") and activation["goal"] != goal_identity(goal)):
                            cancelled = True
                    prior = self.submissions[key]
                    self.submissions[key] = {**prior, 'status': 'cancelled' if cancelled else 'unknown'}
                    try:
                        self._save_ledger()
                    except Exception:
                        self.submissions[key] = prior
                        raise
                try:
                    if cancelled:
                        return
                    self._dispatch(session, key, entry)
                except DispatchInputUnavailable as exc:
                    # 원본에 보내기 전에 확인된 실패는 대기열에 보존한다.
                    self._restore_queued(key, input_error=str(exc))
                except QueueDispatchDeferred:
                    self._restore_queued(key)
                finally:
                    with session.condition:
                        session.changed()

    def _dispatch(self, session, key, entry):
        submission_id = key.split(":")[1]
        text = entry["text"]
        try:
            files = self.uploads.resolve(session.id, entry.get('attachments', []))
            if entry.get('references'):
                files += self.workspace(session.id, 'references', {'references': entry['references']})
        except (OSError, ValueError, RemoteUnavailable) as exc:
            raise DispatchInputUnavailable(ATTACHMENT_UNAVAILABLE) from exc
        # CLI start already adds context.fileAttachments to its prompt.
        if session.runtime != 'cli':
            text = attachment_prompt(text, files)
        request = {"threadId": session.id, "input": [{"type": "text", "text": text, "text_elements": []}], "clientUserMessageId": submission_id}
        request['input'].extend({'type': 'localImage', 'path': f['path']} for f in files if f['image'])
        context = {'attachments': [], 'commentAttachments': []}
        if files:
            context['fileAttachments'] = [{'path': f['path'], 'label': f['name']} for f in files]
            # Prepared native turns render this metadata directly; fileAttachments
            # alone is composer input and does not populate the desktop message.
            context['attachments'] = [dict(path=f['path'], fsPath=f['path'], label=f['name'],
                                           **({'isImageAttachment': True} if f['image'] else {})) for f in files]
            context['localTurnMetadata'] = {'fileAttachmentCount': sum(not f['image'] for f in files)}
        if entry.get("workMode") is not None:
            with session.condition:
                current = session.state
                model = current.get("latestModel") or (current.get("latestCollaborationMode") or {}).get("settings", {}).get("model")
                effort = _turn_effort(current)
            if not model:
                raise ValueError("모델 설정을 사용할 수 없습니다. 모드 전환 전에 다시 연결")
            request["collaborationMode"] = {"mode": "plan" if entry["workMode"] == "plan" else "default",
                                            "settings": {"model": model, "reasoning_effort": effort, "developer_instructions": None}}
        request["input"].extend({"type": "skill", "name": s["name"], "path": s["path"]} for s in entry.get("skills", []))
        def verify_queue_target():
            if entry.get('queueAccount') and self._management_identity(session.id) != entry['queueAccount']:
                raise QueueDispatchDeferred('계정 연결이 변경되었습니다. 원래 계정의 대기열에서 다시 확인하세요.')
            if entry['mode'] in ('queue', 'send'):
                with session.condition:
                    if not session.queue_idle():
                        raise QueueDispatchDeferred('채팅이 다시 실행 중입니다. 작업이 끝나면 대기 메시지를 보냅니다.')

        write_options = {'before_write': verify_queue_target} if entry['mode'] == 'queue' or entry.get('queueAccount') else {}
        if entry["mode"] != "steer":
            response = self._call(session, "thread-follower-start-turn", {
                "turnStart": {"request": request, "context": {"inheritThreadSettings": True, **context}}}, timeout=90, **write_options)
            _remember_started_turn(session, response)
        else:
            response = self._call(session, "thread-follower-steer-turn", {
                "input": request["input"], "clientUserMessageId": submission_id,
                "restoreMessage": {"request": request, "context": context},
                "attachments": context['attachments']}, timeout=30, **write_options)
        with self.submit_lock:
            self.submissions[key]["status"] = "accepted"
            self.submissions[key].pop('queueInputError', None)
            self._save_ledger()
            answered = self._remember_accepted_answer(key, self.submissions[key])
        with session.condition:
            session.changed(watch=answered)
        return {"status": "accepted", "id": submission_id, "result": response}

    @operation
    def compact(self, thread_id, request_id):
        session = self.session(thread_id, attach=False)
        with session.action_lock:
            def prepare():
                with session.condition:
                    identity = (session.runtime, session.owner)
                    if not session.connected or not session.owner:
                        raise ValueError('먼저 원본 세션에 연결한 후 컨텍스트를 압축하세요.')
                if session.runtime == 'cli':
                    self.cli_sessions.refresh(thread_id)
                else:
                    try:
                        self.assert_desktop_idle(timeout=8, identifiers=[thread_id])
                    except ValueError as exc:
                        raise ValueError('기본 세션이 사용 중이거나 상태를 일시적으로 확인할 수 없습니다. 나중에 컨텍스트를 압축하세요.') from exc
                with session.condition:
                    view = session.view()
                    if (not session.connected or identity != (session.runtime, session.owner) or
                            view['status'] != 'idle' or view['requests'] or
                            any(turn.get('status') == 'inProgress' for turn in ordered_turns(session.state))):
                        raise ValueError('컨텍스트를 압축하기 전에 현재 작업이 끝날 때까지 기다렸다가 원래 세션 연결을 확인하세요.')
                return lambda: self._call(session, 'thread-follower-compact-thread', {})
            return self.compact_commands.perform(thread_id, request_id, prepare)

    def interrupt(self, thread_id):
        session = self._target(thread_id)
        with session.condition:
            turns = ordered_turns(session.state)
            active = next((t for t in reversed(turns) if t.get("status") == "inProgress"), None)
            turn_id = (active or (turns[-1] if turns else {})).get('turnId')
        # Record intent before the RPC: a stale failure snapshot cannot revive a
        # manually stopped task, even when its native stop result is delayed.
        if self.accounts is not None:
            self.accounts.monitor.continuation.note_manual_stop(thread_id, turn_id)
        if not active or not active.get('turnId'):
            raise ValueError("当前没有可停止的任务")
        return self._call(session, "thread-follower-interrupt-turn", {"mode": "user-stop", "expectedTurnId": turn_id})

    def full_history(self, thread_id):
        session = self.session(thread_id, attach=False)
        if session.origin in ('cli', 'ide') and not (session.origin == 'ide' and session.connected and session.runtime == 'desktop'):
            fallback = self.store.history(thread_id, turn_limit=None)
            session.set_history(fallback)
            return {"loaded": True}
        session = self._target(thread_id)
        if getattr(self.ipc, 'hosted', False) and (session.owner or '').startswith('desktop-runtime:') and (
                'turnsPagination' in (session.state or {})):
            saved = self.store.history(thread_id, turn_limit=None)
            session.set_history(saved)
            return {"loaded": True}
        return self._call(session, "thread-follower-load-complete-history", {}, timeout=180)

    def _skip_question(self, thread_id, request_id, response):
        if (set(response) != {'action', 'questionId'} or not isinstance(request_id, str)
                or not isinstance(response.get('questionId'), str)):
            raise ValueError("잘못된 건너뛰기 요청")
        question_id = response['questionId']
        # This only changes gateway presentation; it never activates a native owner.
        session = self.session(thread_id, attach=False)
        with session.action_lock:
            if not self.question_skips.contains(thread_id, request_id, question_id):
                if self._async_reply_receipt(thread_id, request_id):
                    raise ValueError('This response was already submitted. Check the original conversation.')
                with session.condition:
                    if not session.connected:
                        raise ValueError("먼저 원래 채팅에 연결하세요.")
                    pending = next((r for r in async_requests(session.state) if r['id'] == request_id), None)
                    if not pending or question_id not in {q['id'] for q in pending['params']['questions']}:
                        raise ValueError('이 요청은 처리되었거나 만료되었습니다.')
                    self.question_skips.skip(thread_id, request_id, question_id)
                    session.changed(watch=True)
            return {'status': 'skipped', 'questionId': question_id}

    def _remember_accepted_answer(self, key, entry):
        # 표시 경로는 session.condition을 잡고 있어 submit_lock으로 원장을
        # 다시 읽을 수 없다. 확정된 접수의 질문 ID만 별도로 색인한다.
        request_id = entry.get('asyncRequestId')
        if entry.get('status') != 'accepted' or not isinstance(request_id, str) or not request_id.startswith('async:'):
            return False
        thread_id, _, identifier = key.partition(':')
        text = entry.get('text')
        try:
            if not isinstance(text, str) or identifier != str(uuid.uuid5(uuid.UUID(thread_id), request_id + text)):
                return False
        except ValueError:
            return False
        ids = [r['questionItemId'] for r in question_replies(text)
               if isinstance(r.get('questionItemId'), str) and isinstance(r.get('answer'), str)]
        if not ids:
            return False
        self.question_skips.mark_accepted(thread_id, request_id, ids)
        return True

    def _async_reply_receipt(self, thread_id, request_id, response=None):
        if not isinstance(request_id, str) or not request_id.startswith('async:'):
            return None
        prefix = thread_id + ':'
        namespace = uuid.UUID(thread_id)
        with self.submit_lock:
            for key, entry in self.submissions.items():
                # Hiding an unconfirmed send does not prove that the owner rejected it.
                if not key.startswith(prefix) or entry.get('status') not in ('accepted', 'unknown', 'ignored'):
                    continue
                text = entry.get('text')
                recorded = entry.get('asyncRequestId')
                identifier = key[len(prefix):]
                if recorded is None:
                    # Existing receipts used a message ID derived from the request
                    # and its text. Match that identity before trusting an old row.
                    if not isinstance(text, str) or not text.startswith('<send_user_message_question_reply>\n'):
                        continue
                    if identifier != str(uuid.uuid5(namespace, request_id + text)):
                        continue
                elif recorded != request_id:
                    continue
                replies = {r['questionItemId']: [r['answer']] for r in question_replies(text or '')
                           if isinstance(r.get('questionItemId'), str) and isinstance(r.get('answer'), str)}
                if not replies:
                    continue
                if response is not None and response != {'answers': replies}:
                    raise ValueError('This response was already submitted. Check the original conversation.')
                status = 'accepted' if entry['status'] == 'accepted' else 'unknown'
                return {'status': status, 'duplicate': True, 'id': identifier}
        return None

    @staticmethod
    def _async_reply_text(pending, response):
        questions = pending['params']['questions']
        answers = response.get('answers', {})
        if (set(response) != {'answers'} or not isinstance(answers, dict)
                or set(answers) != {q['id'] for q in questions}
                or any(not isinstance(v, list) or len(v) != 1 or not isinstance(v[0], str)
                       or not v[0].strip() or len(v[0]) > 20000 for v in answers.values())):
            raise ValueError('모든 질문에 답변해 주세요.')
        replies = [{'questionItemId': q['id'], 'question': q['question'], 'answer': answers[q['id']][0]}
                   for q in questions]
        return '<send_user_message_question_reply>\n' + json.dumps(replies, ensure_ascii=False, separators=(',', ':')) + '\n</send_user_message_question_reply>'

    def respond(self, thread_id, request_id, response):
        if response.get('action') == 'skip' and 'questionId' in response:
            return self._skip_question(thread_id, request_id, response)
        session = self._target(thread_id)
        receipt = self._async_reply_receipt(thread_id, request_id, response)
        if receipt:
            return receipt
        plan_id = str(uuid.uuid5(uuid.UUID(thread_id), "plan:" + str(request_id)))
        with self.submit_lock:
            prior = copy.deepcopy(self.submissions.get(thread_id + ":" + plan_id))
        if prior and prior.get("planResponse"):
            if prior["planResponse"] != {"requestId": request_id, **response}:
                raise ValueError("이 계획에 대해 다른 작업이 이미 제출되었습니다. 대화를 확인하세요")
            return {"status": prior["status"], "duplicate": True, "id": plan_id}
        with session.condition:
            async_pending = next((r for r in session.pending_requests() if r["id"] == request_id and r["method"] == "bridge/requestUserInputAsync"), None)
            active = (session.state or {}).get("threadRuntimeStatus", {}).get("type") == "active"
        if async_pending:
            text = self._async_reply_text(async_pending, response)
            submission = str(uuid.uuid5(uuid.UUID(thread_id), request_id + text))
            # Resolve the owner before taking action_lock, then recheck questions
            # inside send's lock so a concurrent skip cannot submit a stale answer.
            return self.send(thread_id, text, submission, "steer" if active else "send",
                             _async_response=(request_id, response))
        with session.condition:
            pending = next((r for r in session.state.get("requests", []) if str(r.get("id")) == str(request_id)), None)
            if not pending:
                raise ValueError("이 요청은 처리되었거나 만료되었습니다.")
            pending = copy.deepcopy(pending)
        if not normalize_request(pending)["supported"]:
            raise ValueError("이러한 요청은 데스크탑에서 해주세요 App 중간 처리")
        method = pending.get("method", "")
        params = pending.get("params", {})
        if method == "item/plan/requestImplementation":
            action = response.get("action")
            if action == "implement" and set(response) == {"action"}:
                plan = params.get("planContent")
                if not isinstance(plan, str) or not plan.strip():
                    raise ValueError("계획이 로드되지 않았습니다. 새로고침하고 다시 시도해 보세요.")
                text, work_mode = "Implement the following plan:\n\n" + plan, "default"
            elif action == "revise" and set(response) == {"action", "text"} and isinstance(response.get("text"), str) and response["text"].strip():
                text, work_mode = response["text"], "plan"
            else:
                raise ValueError("계획 구현을 선택하거나 요청된 변경 사항을 입력하세요.")
            return self.send(thread_id, text, plan_id, work_mode=work_mode,
                             plan_response={"requestId": request_id, **response})
        mapping = {
            "item/commandExecution/requestApproval": "thread-follower-command-approval-decision",
            "item/fileChange/requestApproval": "thread-follower-file-approval-decision",
            "item/permissions/requestApproval": "thread-follower-permissions-request-approval-response",
            "item/tool/requestUserInput": "thread-follower-submit-user-input",
            "tool/requestUserInput": "thread-follower-submit-user-input",
            "mcpServer/elicitation/request": "thread-follower-submit-mcp-server-elicitation-response",
        }
        if method == 'item/tool/requestOptionPicker' and session.runtime == 'cli':
            mapping[method] = 'direct-option-picker-response'
        if method not in mapping:
            raise ValueError("이러한 요청은 데스크탑에서 해주세요 App 중간 처리")
        with session.action_lock:
            owner = session.owner
            epoch = session.connection_epoch
            if session.runtime == 'desktop' and self.ipc.owner(thread_id,host=self.native_host) != owner:
                raise ValueError('This request changed or expired. Review the latest request.')
            if session.runtime == 'desktop' and 'reviewedRequest' in response:
                with session.condition:
                    previous_snapshot = session.approval_snapshot_sequence
                    self.ipc.follow(thread_id,owner,host=self.native_host)
                    received = session.condition.wait_for(lambda: session.approval_snapshot_sequence>previous_snapshot or
                        not session.connected or session.owner!=owner or session.connection_epoch!=epoch,timeout=6)
                    if not received:
                        raise ValueError('The owner could not confirm this request. Check the original conversation.')
            with session.condition:
                if not session.connected or session.owner != owner or session.connection_epoch != epoch:
                    raise ValueError('This request changed or expired. Review the latest request.')
                active_requests = (session.state or {}).get('requests', [])
                original = next((r for r in active_requests if str(r.get('id'))==str(request_id)),None)
                if not original or request_snapshot(original)!=request_snapshot(pending):
                    raise ValueError('This request changed or expired. Review the latest request.')
                result = native_request_response(original,response,session.state)
                key = (owner,request_snapshot(original))
                session.approval_claims.intersection_update((owner,request_snapshot(r)) for r in active_requests)
                if key in session.approval_claims:
                    raise ValueError('This response was already submitted. Check the original conversation.')
                session.approval_claims.add(key)
            payload = {'requestId':pending['id']}
            if method in ('item/commandExecution/requestApproval','item/fileChange/requestApproval'):
                payload.update(result)
            else:
                payload['response'] = result
            # Direct runtime clients also check the original request under their
            # own lock immediately before claiming its native JSON-RPC ID.
            if session.runtime == 'cli' and 'reviewedRequest' in response:
                return self._call(session, mapping[method], payload, reviewed_request=request_snapshot(pending))
            return self._call(session, mapping[method], payload)

    def assert_detachable(self):
        """Check gateway-owned work before removing an already disabled entry."""
        with self.submit_lock, self.create_lock, self.message_lock:
            for ledger in (self.submissions, self.creations, self.message_actions, self.goal_commands):
                if any(row.get('status', row.get('state')) in ('queued', 'unknown', 'pending', 'sent')
                       for row in ledger.values()):
                    raise ValueError('此客户端有排队或待核对操作，请先处理后再移除')
            if any(not row.get('id') for row in self.creations.values()):
                raise ValueError('이 클라이언트에는 확인해야 할 새로운 채팅이 있습니다. 제거하기 전에 처리하십시오.')
        if self.accounts:
            with self.accounts.lock:
                if (self.accounts.enrollment or {}).get('phase') in ('starting', 'waiting'):
                    raise ValueError('이 클라이언트는 로그인 중입니다. 제거하기 전에 로그인을 완료하거나 취소하십시오.')
        with self.terminals.startup_lock, self.terminals.lock:
            if any(not job.done.is_set() for job in
                   (*self.terminals.jobs.values(), *self.terminals.sessions.values())):
                raise ValueError('此客户端有未关闭的终端，请先关闭后再移除')
        if self.cli_sessions.cli_connections():
            raise ValueError('먼저 이 클라이언트를 해제하십시오. CLI 연결 후 구성 제거')
        with self.side_chats.lock:
            if any(not chat.closed for chat in self.side_chats.chats.values()):
                raise ValueError('구성을 제거하기 전에 이 클라이언트에 대한 기존 사이드 채팅을 종료하세요.')

    def close(self):
        with self.entry_gate if self.entry_gate is not None else nullcontext():
            self._close()

    def _close(self):
        self.terminals.close()
        self.side_chats.close()
        if self.cli_access:
            self.cli_access.close()
        if getattr(self, 'wsl_accounts', None):
            self.wsl_accounts.close()
        self.closed.set()
        self.cli_maintenance.cancel()
        if hasattr(self.catalog_reader, 'stop_model_refresh'):
            self.catalog_reader.stop_model_refresh()
        with self.native_model_lock:
            for timer in self.native_model_timers.values():
                timer.cancel()
            self.native_model_timers.clear()
        if self.entries is not None:
            self.entries.close()
        if self.accounts:
            self.accounts.monitor.close()
            self.accounts.login_cancel.set()
            self.accounts.reset_forecast.close()
            with self.accounts.lock:
                for timer in self.accounts.api_model_timers.values():
                    timer.cancel()
                self.accounts.api_model_timers.clear()
                for catalog in self.accounts.saved_model_catalogs.values():
                    catalog.stop_model_refresh()
        for bridge in list(self.remote_bridges.values()):
            bridge.close()
        with self.lock:
            sessions = list(self.live.values())
        for session in sessions:
            with session.condition:
                session.condition.notify_all()
            try:
                if (session.connected or session.discovering) and session.runtime != "cli":
                    self.ipc.follow(session.id, session.owner, False, host=self.native_host)
            except IPCError:
                pass
        self.ipc.close()
        self.cli_sessions.close()
        if self.goal:
            self.goal.close()
