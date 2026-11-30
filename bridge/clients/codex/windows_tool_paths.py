"""Return Windows Desktop's bundled tools to their native CLI at the stdio boundary."""
import contextlib
import json
import ntpath
import os
from pathlib import Path
import re
import stat
import tempfile


TOOLS = ('node_repl', 'cua_repl', 'artifact_session')
CLI_KEYS = tuple(('mcp_servers', tool, 'env', 'CODEX_CLI_PATH') for tool in TOOLS)


class WindowsToolPaths:
    def __init__(self, config, dispatcher=None):
        self.cli = config['cli']
        self.home = Path(config['home'])
        self.managed_manifest = False
        self.relays = {ntpath.normcase(ntpath.normpath(config['launcher']))}
        if dispatcher:
            self.relays.add(ntpath.normcase(ntpath.normpath(dispatcher['image'])))

    def owns(self, value):
        return (isinstance(value, str) and (ntpath.isabs(value) or os.path.isabs(value))
                and ntpath.normcase(ntpath.normpath(value)) in self.relays)

    def environment(self, parent, family, *, main=False):
        env = dict(parent)
        env.pop('CMB_CODEX_DESKTOP_CONFIGURATION', None)
        env.pop('CMB_CODEX_DESKTOP_SANDBOX', None)
        if family:
            env['CODEX_WINDOWS_SANDBOX_PACKAGE_FAMILY'] = family
        if self.owns(env.get('CODEX_CLI_PATH')):
            if main:
                del env['CODEX_CLI_PATH']
            else:
                env['CODEX_CLI_PATH'] = self.cli
        if main or self.owns(env.get('CODEX_APP_RUNTIME_CLI_PATH')):
            env['CODEX_APP_RUNTIME_CLI_PATH'] = self.cli
        if main:
            resources = ntpath.dirname(self.cli)
            previous = env.get('PATH', '')
            env['PATH'] = resources + (';' + previous if previous else '')
        return env

    def _setting(self, prefix, value):
        # Desktop accepts both dotted keys and nested tables (including batch edits at a parent key).
        if prefix in CLI_KEYS:
            return self.cli if self.owns(value) else value
        if not isinstance(value, dict) or not any(key[:len(prefix)] == prefix for key in CLI_KEYS):
            return value
        result = value
        for key, original in value.items():
            replacement = self._setting(prefix + tuple(key.split('.')), original)
            if replacement is not original:
                if result is value:
                    result = dict(value)
                result[key] = replacement
        return result

    def request(self, message):
        method, params = message.get('method'), message.get('params')
        if not isinstance(params, dict):
            return message
        if method in ('thread/start', 'thread/resume', 'thread/fork'):
            self.repair_manifest()
            old = params.get('config')
            new = self._setting((), old)
            if new is not old:
                return {**message, 'params': {**params, 'config': new}}
        elif method == 'config/batchWrite' and isinstance(params.get('edits'), list):
            self.repair_manifest()
            edits = list(params['edits'])
            for index, edit in enumerate(edits):
                if isinstance(edit, dict) and isinstance(edit.get('keyPath'), str) and 'value' in edit:
                    value = self._setting(tuple(edit['keyPath'].split('.')), edit['value'])
                    if value is not edit['value']:
                        edits[index] = {**edit, 'value': value}
            if any(a is not b for a, b in zip(edits, params['edits'])):
                return {**message, 'params': {**params, 'edits': edits}}
        return message

    def repair_manifest(self):
        # Some Desktop versions regenerate this managed file separately from thread configuration.
        # Limit the repair to installed numeric versions of this one bundled plugin.
        if not self.managed_manifest:
            return
        root = self.home / 'plugins/cache/openai-bundled/unified-computer-use'
        try:
            for version in root.iterdir():
                if re.fullmatch(r'\d+(?:\.\d+)+', version.name):
                    self._repair_file(version / '.mcp.json')
        except OSError:
            return

    def _repair_file(self, path):
        temporary = None
        try:
            for ancestor in (path, *path.parents):
                info = ancestor.lstat()
                if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                    return
            info = path.stat()
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 1024 * 1024:
                return
            original = path.read_bytes()
            data = json.loads(original)
            env = data['mcpServers']['cua_repl']['env']
            if not self.owns(env['CODEX_CLI_PATH']):
                return
            env['CODEX_CLI_PATH'] = self.cli
            with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent,
                                             prefix='.mcp-', suffix='.tmp', delete=False) as stream:
                temporary = Path(stream.name)
                json.dump(data, stream, ensure_ascii=False, indent=2)
                stream.write('\n')
            # Leave a concurrent Desktop refresh, locked file or replaced destination alone.
            if os.path.samestat(path.lstat(), info) and path.read_bytes() == original:
                os.replace(temporary, path)
        except (OSError, ValueError, TypeError, KeyError):
            pass
        finally:
            if temporary is not None:
                with contextlib.suppress(OSError):
                    temporary.unlink(missing_ok=True)
