"""Extract bounded inline tool images without fetching URLs or reading paths."""
import base64
import binascii
import copy
import hashlib
import json
import re
import threading
from collections import OrderedDict

from bridge.clients.codex.ipc_json import StoredString, has_stored_text
from bridge.features.workspace.uploads import image_type

MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_TOTAL_BYTES = 16 * 1024 * 1024
MAX_IMAGES = 20
MAX_DEPTH = 10
MAX_NODES = 4096
MAX_JSON_CHARS = 32 * 1024 * 1024
# Unscanned values past the budget share this JSON-character allowance per
# output; the rest is replaced so public views never carry unscanned bulk.
MAX_UNSCANNED_CHARS = 16 * 1024
RASTER_TYPES = {'image/png': 'png', 'image/jpeg': 'jpg', 'image/gif': 'gif', 'image/webp': 'webp'}

# functions.exec records the JavaScript sent to the tool. Skip quoted samples
# and comments so displaying code about a screenshot is not a computer action.
LINUX_CALL = re.compile(
    r"""//[^\n\r]*|/\*[\s\S]*?(?:\*/|$)|"(?:\\[\s\S]|[^"\\])*"|'(?:\\[\s\S]|[^'\\])*'|`(?:\\[\s\S]|[^`\\])*`"""
    r"""|\btools\s*\.\s*mcp__computer_use_linux__(?P<action>[a-z][a-z_0-9]{0,63})\s*\("""
)


def label_computer_use(row, item):
    """결과나 첨부가 도착하기 전에도 원래 호출의 도구와 작업 제목을 식별한다."""
    provider = item.get('server') or item.get('namespace') or ''
    name = item.get('tool') or item.get('toolName') or item.get('name') or ''
    if not isinstance(provider, str) or not isinstance(name, str):
        return
    if name.startswith('mcp__'):
        provider, _, name = name.removeprefix('mcp__').partition('__')
    elif '.' in name and not provider:
        provider, name = name.rsplit('.', 1)
    provider = provider.removeprefix('mcp__').replace('-', '_')
    args = item.get('arguments', item.get('input', ''))
    if isinstance(args, str) and args.lstrip().startswith('{'):
        try:
            args = json.loads(args)
        except (ValueError, RecursionError):
            pass  # Raw functions.exec JavaScript can also begin with a block.
    if provider == 'computer_use_linux' and re.fullmatch(r'[a-z][a-z_0-9]{0,63}', name):
        # Linux's "title" is a window selector, not a description of the action.
        row.update(title='computer_use_linux · ' + name, computerUse={'action': name})
        return
    # A task title belongs to the call. Its result may arrive later with any
    # combination of text and images, from any tool.
    if isinstance(args, dict):
        for field in ('title', 'completion_summary'):
            label = args.get(field)
            if isinstance(label, str) and label.strip():
                original_tool = ' · '.join(filter(None, (provider, name)))
                row.update(title=original_tool or row.get('title'), computerUse={'title': ' '.join(label.split())[:240]})
                return
    if provider == 'cua_repl' and name == 'js':
        row.update(title='cua_repl · js', computerUse={'action': 'js'})
    elif name == 'exec' and provider in ('', 'functions'):
        code = args.get('code', args.get('input')) if isinstance(args, dict) else args
        if not isinstance(code, str) or 'mcp__computer_use_linux__' not in code:
            return
        methods = {match['action'] for match in LINUX_CALL.finditer(code) if match['action']}
        if methods:
            action = next(iter(methods)) if len(methods) == 1 else 'multiple'
            row.update(title='functions.exec', computerUse={'action': action})


def json_size_within(value, limit, *, ensure_ascii):
    """Count JSON characters up to a limit without materializing the whole value."""
    size = 0
    for chunk in json.JSONEncoder(ensure_ascii=ensure_ascii).iterencode(value):
        size += len(chunk)
        if size > limit:
            return None
    return size


def _stored_leaves(value):
    if isinstance(value, StoredString):
        yield value
    elif isinstance(value, (dict, list, tuple)):
        for part in value.values() if isinstance(value, dict) else value:
            yield from _stored_leaves(part)


def _unscanned_size(value, limit):
    if isinstance(value, str):
        return value.chars if isinstance(value, StoredString) else len(value)
    size = json_size_within(value, limit, ensure_ascii=False)
    if size is None:
        return None
    # JSONEncoder sees only the preview. Reject oversized tails before reading them
    # and count escaping for the remaining, bounded characters.
    for text in _stored_leaves(value):
        if text.chars - len(text) > limit - size:
            return None
        tail = text.slice(len(text), text.chars)
        size += len(json.dumps(tail, ensure_ascii=False)) - 2
        if size > limit:
            return None
    return size


def decode_tool_image(data, mime):
    if (not isinstance(mime, str) or mime not in RASTER_TYPES or not isinstance(data, str)
            or len(data) > ((MAX_IMAGE_BYTES + 2) // 3) * 4):
        return None
    try:
        raw = base64.b64decode(data, validate=True)
    except (ValueError, binascii.Error):
        return None
    return raw if len(raw) <= MAX_IMAGE_BYTES and image_type(raw) == mime else None


class _StoredImage:
    __slots__ = ('data', 'start')

    def __init__(self, data, start=0):
        self.data, self.start = data, start

    def __deepcopy__(self, memo):
        return self

    def __eq__(self, other):
        return (isinstance(other, _StoredImage) and self.start == other.start
                and self.data.digest == other.data.digest)

    @property
    def size(self):
        return self.data.chars - self.start

    def chunks(self):
        step = 64 * 1024  # a multiple of four base64 characters
        for start in range(self.start, self.data.chars, step):
            end = min(start + step, self.data.chars)
            text = self.data.slice(start, end)
            if end < self.data.chars and '=' in text:
                raise ValueError('Premature base64 padding')
            yield base64.b64decode(text, validate=True)

    def evidence(self, mime):
        digest = hashlib.sha256()
        size = 0
        try:
            for chunk in self.chunks():
                if not size and image_type(chunk) != mime:
                    return None
                size += len(chunk)
                if size > MAX_IMAGE_BYTES:
                    return None
                digest.update(chunk)
        except (ValueError, binascii.Error):
            return None
        return (digest.hexdigest(), size) if size else None


def complete_clipped_image(data, mime, saved_images):
    """Match both ends and the exact length of a validated image from this call."""
    marker = re.search(r'…([1-9][0-9]{0,7}) chars truncated…', data)
    if not marker or marker.start() < 32 or len(data) - marker.end() < 32:
        return data
    head, tail = data[:marker.start()], data[marker.end():]
    length = len(head) + int(marker[1]) + len(tail)
    matches = []
    for image in saved_images:
        if image.get('mime') != mime:
            continue
        encoded = image['data']
        if isinstance(encoded, _StoredImage):
            saved = encoded.data
            match = (encoded.size == length and
                     saved.slice(encoded.start, encoded.start + len(head)) == head and
                     saved.slice(saved.chars - len(tail), saved.chars) == tail)
        else:
            match = len(encoded) == length and encoded.startswith(head) and encoded.endswith(tail)
        if match:
            matches.append(encoded)
    return matches[0] if len(matches) == 1 else data


def inspect_tool_images(output, *, remember=None, saved_images=(), image_storage=None):
    """Return sanitized output, verified images and evidence an image was present."""
    images, seen_data = [], {}
    total = nodes = parsed_chars = kept = 0
    exhausted = False
    has_image_content = False

    def unscanned(value):
        # One allowance covers every unscanned value in this output, so many
        # small blocks cannot add up to the bulk a single block may not carry.
        nonlocal kept, exhausted
        if not exhausted:
            try:
                size = _unscanned_size(value, MAX_UNSCANNED_CHARS - kept)
            except (TypeError, ValueError, RecursionError):
                size = None
            if size is not None and kept + size <= MAX_UNSCANNED_CHARS:
                kept += size
                return value
            exhausted = True
        return {'type': 'omitted', 'reason': 'toolOutputBudget'}

    def image_block(value, *, surface=False):
        nonlocal total, has_image_content
        has_image_content = True
        data, mime = value.get('data'), value.get('mimeType')
        url = value.get('imageUrl', value.get('image_url', value.get('url')))
        if isinstance(url, dict):
            url = url.get('url')
        if isinstance(url, str) and url.startswith('data:'):
            header, comma, inline = url.partition(',')
            mime = header[5:-7] if comma and header.endswith(';base64') else None
            data = _StoredImage(url, len(header) + 1) if mime and isinstance(url, StoredString) else inline
        elif isinstance(data, StoredString):
            data = _StoredImage(data)
        elif not isinstance(data, str):
            # Some live results retain only the gateway preview id. Use
            # bytes already verified for this exact saved turn and call.
            match = next((img for img in saved_images if img.get('desktopId') == value.get('preview')
                          and img.get('mime') == mime), None)
            if match is None:
                return value
            data = match['data']
        placeholder = {'type': 'image', 'preview': 'unavailable'}
        if not isinstance(data, (str, _StoredImage)) or not isinstance(mime, str) or mime not in RASTER_TYPES:
            return placeholder
        if isinstance(data, str) and '…' in data:
            if saved_images:
                data = complete_clipped_image(data, mime, saved_images)
            if isinstance(data, str) and '…' in data:
                return placeholder
        stored = isinstance(data, _StoredImage)
        if surface and mime == 'image/jpeg':
            # Browser screenshot data URLs have a complete JPEG end marker.
            # Reject damaged payloads before allocating their full decoded body.
            try:
                tail = data.data.slice(max(data.start, data.data.chars - 8), data.data.chars) if stored else data[-8:]
                if not base64.b64decode(tail, validate=True).endswith(b'\xff\xd9'):
                    return placeholder
            except (ValueError, binascii.Error):
                return placeholder
        key = (mime, data.data.digest, data.start) if stored else (mime, data)
        known = seen_data.get(key)
        if known is not None:
            return {'type': 'image', 'mimeType': mime, 'preview': known}
        # Base64 length bounds decoded bytes before allocating them. A
        # repeated accepted payload was handled above even at the limit.
        remaining = min(MAX_IMAGE_BYTES, MAX_TOTAL_BYTES - total)
        size = data.size if stored else len(data)
        if len(images) >= MAX_IMAGES or remaining <= 0 or size > ((remaining + 2) // 3) * 4:
            return placeholder
        raw = None if stored else decode_tool_image(data, mime)
        evidence = data.evidence(mime) if stored else (hashlib.sha256(raw).hexdigest(), len(raw)) if raw else None
        if evidence is None:
            return placeholder
        identifier, decoded_size = evidence
        if total + decoded_size > MAX_TOTAL_BYTES:
            return placeholder
        seen_data[key] = identifier
        if identifier not in (image['desktopId'] for image in images):
            total += decoded_size
            if image_storage is not None and not stored:
                # An escaped JSON result can yield an image only after parsing and validation.
                retained = image_storage.retain_image(data)
                if retained is not None:
                    offset, digest = retained
                    data = _StoredImage(StoredString(data[:256], image_storage, offset, len(data),
                                                     len(data), digest, [(i, i) for i in range(0, len(data), 65536)]))
            images.append({'type': 'toolImage', 'desktopId': identifier, 'mime': mime,
                           'name': 'Image ' + str(len(images) + 1) + '.' + RASTER_TYPES[mime], 'data': data})
            if remember is not None and raw is not None and isinstance(data, str):
                remember(identifier, mime, data, raw)
        return {'type': 'image', 'mimeType': mime, 'preview': identifier}

    def surface_meta(meta):
        # The desktop browser puts screenshots in tool metadata as well as MCP content.
        # Retain page and tab metadata, but never publish or navigate to the screenshot URL.
        nonlocal has_image_content
        surface = meta.get('codex/toolSurface') if isinstance(meta, dict) else None
        shot = surface.get('screenshot') if isinstance(surface, dict) else None
        if not isinstance(shot, dict) or not isinstance(shot.get('url'), str):
            return meta
        url = shot['url']
        has_image_content = True
        preview = {'type': 'image', 'preview': 'unavailable'}
        if url.startswith('data:image/'):
            preview = image_block({'type': 'image', 'image_url': url}, surface=True)
        safe_shot = {k: v for k, v in shot.items() if k != 'url'}
        safe_shot['preview'] = preview.get('preview', 'unavailable')
        return {**meta, 'codex/toolSurface': {**surface, 'screenshot': safe_shot}}

    def walk(value, depth=0):
        nonlocal total, nodes, parsed_chars, has_image_content
        nodes += 1
        if depth > MAX_DEPTH or nodes > MAX_NODES:
            return unscanned(value)
        if isinstance(value, str):
            candidate = value.lstrip()
            if isinstance(value, StoredString) and candidate.startswith(('{', '[')):
                body = value.read(MAX_JSON_CHARS - parsed_chars)
                if body is None:
                    return unscanned({'type': 'omitted', 'reason': 'toolOutputBudget'})
                value, candidate = body, body.lstrip()
            if not candidate.startswith(('{', '[')):
                return value
            if parsed_chars + len(value) > MAX_JSON_CHARS:
                return unscanned(value)
            parsed_chars += len(value)
            try:
                parsed = json.loads(value)
            except (ValueError, RecursionError):
                return value
            clean = walk(parsed, depth + 1)
            return json.dumps(clean, ensure_ascii=False) if clean != parsed else value
        if isinstance(value, list):
            clean = []
            for index, part in enumerate(value):
                if exhausted:
                    # One marker for the rest; per-item markers would outgrow short items.
                    clean.append({'type': 'omitted', 'reason': 'toolOutputBudget', 'items': len(value) - index})
                    break
                clean.append(walk(part, depth + 1))
            return clean
        if not isinstance(value, dict):
            return value
        # Codex rollouts use input_image; app-server dynamic tools use inputImage.
        if value.get('type') in ('image', 'image_url', 'output_image', 'input_image', 'inputImage'):
            return image_block(value)
        # Only decode known result envelopes and text content blocks, never arbitrary fields.
        keys = {'content', 'contentItems', 'result'}
        if value.get('type') in ('text', 'output_text', 'input_text', 'inputText'):
            keys.add('text')
        clean = {key: walk(part, depth + 1) if key in keys else part for key, part in value.items()}
        if '_meta' in value:
            clean['_meta'] = surface_meta(value['_meta'])
        return clean

    try:
        clean = walk(output)
    finally:
        # Break the recursive closure immediately so it cannot keep image bytes
        # or an entire history file alive until the next cyclic collection.
        del walk
    return clean, images, has_image_content


def extract_tool_images(output, *, remember=None, saved_images=()):
    return inspect_tool_images(output, remember=remember, saved_images=saved_images)[:2]


def public_turns(turns, *, image_previews=True, include_file_diffs=False):
    """일반 응답의 패치 본문을 제외한다. 내부 타임라인만 파일별 상세 조회용 참조를 보관한다."""
    def message(row):
        attachments = row.get('attachments')
        if not isinstance(attachments, list) or not any(
                isinstance(a, dict) and a.get('type') == 'toolImage' and
                ('data' in a or not image_previews) for a in attachments):
            return row
        clean = [
            {k: v for k, v in a.items() if k != 'data'}
            if isinstance(a, dict) and a.get('type') == 'toolImage' else a for a in attachments
            if image_previews or not (isinstance(a, dict) and a.get('type') == 'toolImage')]
        return {**row, 'attachments': clean}

    result = []
    for turn in turns:
        messages = [message(row) for row in turn.get('messages', [])]
        changed = any(new is not old for new, old in zip(messages, turn.get('messages', [])))
        changes = turn.get('fileChanges')
        if 'diff' in turn or isinstance(changes, list):
            clean = {key: value for key, value in turn.items() if key != 'diff'}
            if isinstance(changes, list) and not include_file_diffs:
                clean['fileChanges'] = [{key: change[key] for key in ('path', 'added', 'removed') if key in change}
                                        for change in changes]
            clean['messages'] = messages
            result.append(clean)
        else:
            result.append({**turn, 'messages': messages} if changed else turn)
    return result


class ToolImageCache:
    """Bounded content cache; callers must separately establish thread membership."""

    def __init__(self, output_bytes=64 * 1024 * 1024, image_bytes=40 * 1024 * 1024,
                 max_entries=256):
        self.output_limit = output_bytes
        self.image_limit = image_bytes
        self.max_entries = max_entries
        self.outputs = OrderedDict()
        self.images = OrderedDict()
        self.output_bytes = self.image_bytes = 0
        self.lock = threading.RLock()

    def _put(self, cache, key, value, size, counter, limit):
        if size > limit or self.max_entries <= 0:
            return
        previous = cache.pop(key, None)
        used = getattr(self, counter) - (previous[1] if previous else 0)
        cache[key] = (value, size)
        used += size
        while used > limit or len(cache) > self.max_entries:
            _, (_, removed) = cache.popitem(last=False)
            used -= removed
        setattr(self, counter, used)

    def _remember(self, identifier, mime, data, raw):
        self._put(self.images, identifier, (mime, data, raw), len(raw) + len(data),
                  'image_bytes', self.image_limit)

    def inspect(self, output, *, saved_images=()):
        # Key by content, not mutable item identity: live patches can replace or
        # edit an output in place without changing its tool-call id.
        if has_stored_text(output):
            return inspect_tool_images(output, saved_images=saved_images)
        digest = hashlib.sha256()
        input_size = 0
        encoder = json.JSONEncoder(ensure_ascii=True, separators=(',', ':'))
        for chunk in encoder.iterencode(output):
            input_size += len(chunk)
            if input_size > self.output_limit:
                break
            digest.update(chunk.encode('ascii'))
        key = digest.digest() if input_size <= self.output_limit else None
        if key is not None and saved_images:
            key = (key, tuple(image['desktopId'] for image in saved_images))
        with self.lock:
            entry = self.outputs.get(key) if key is not None else None
            if entry is not None:
                self.outputs.move_to_end(key)
                return copy.deepcopy(entry[0])
            result = inspect_tool_images(output, remember=self._remember, saved_images=saved_images)
            # Conservatively count input plus cached projection and metadata.
            result_size = json_size_within(result, self.output_limit - input_size - 1024,
                                           ensure_ascii=True) if key is not None else None
            size = input_size + result_size + 1024 if result_size is not None else self.output_limit + 1
            if key is not None and size <= self.output_limit:
                self._put(self.outputs, key, copy.deepcopy(result), size,
                          'output_bytes', self.output_limit)
            return result

    def extract(self, output, *, saved_images=()):
        return self.inspect(output, saved_images=saved_images)[:2]

    def preview(self, attachment):
        identifier, mime, data = attachment['desktopId'], attachment.get('mime'), attachment.get('data')
        if isinstance(data, _StoredImage):
            try:
                raw = b''.join(data.chunks())
            except (ValueError, binascii.Error):
                return None
            return raw if hashlib.sha256(raw).hexdigest() == identifier else None
        # Serialize cold decodes so simultaneous thumbnail/viewer requests share
        # the same bytes. This lock never acquires a session lock.
        with self.lock:
            entry = self.images.get(identifier)
            if entry is not None and entry[0][:2] == (mime, data):
                self.images.move_to_end(identifier)
                return entry[0][2]
            raw = decode_tool_image(data, mime)
            if raw is None or hashlib.sha256(raw).hexdigest() != identifier:
                return None
            self._remember(identifier, mime, data, raw)
            return raw


# The limits cover all loaded chats, including remote hosts. Cached bytes do not
# grant access: each session keeps its own current image index.
TOOL_IMAGE_CACHE = ToolImageCache()
