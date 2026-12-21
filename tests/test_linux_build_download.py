import base64
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError

spec = importlib.util.spec_from_file_location('linux_bundle_fixture', Path(__file__).resolve().parents[1]/'scripts/bundle-cloudflared.py')
bundle = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bundle)


class LinuxBuildDownloadTests(unittest.TestCase):
    def test_cloudflared_lock_covers_supported_releases(self):
        lock = json.loads((bundle.ROOT/'scripts/cloudflared-lock.json').read_text())
        self.assertGreaterEqual(tuple(map(int, lock['version'].split('.'))), (2026, 12, 2))
        self.assertEqual(set(lock['assets']), {
            'cloudflared-darwin-amd64.tgz', 'cloudflared-darwin-arm64.tgz',
            'cloudflared-linux-amd64', 'cloudflared-linux-arm64', 'cloudflared-windows-amd64.exe',
        })
        for digest in lock['assets'].values():
            self.assertRegex(digest, r'^[0-9a-f]{64}$')

    def test_linux_bundle_replaces_stale_cache_only_with_verified_release(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(bundle, 'ROOT', Path(tmp)), \
                patch.object(bundle.sys, 'platform', 'linux'), patch.object(bundle.platform, 'machine', return_value='x86_64'):
            name = 'cloudflared-linux-amd64'
            data = b'new release'
            digest = hashlib.sha256(data).hexdigest()
            (bundle.ROOT/'scripts').mkdir()
            (bundle.ROOT/'scripts/cloudflared-lock.json').write_text(json.dumps({
                'version': '2026.12.2', 'assets': {name: digest}}))
            archive = bundle.ROOT/'.tmp/cloudflared'/name
            archive.parent.mkdir(parents=True)
            archive.write_bytes(b'old release')
            with patch.object(bundle, 'urlopen', return_value=io.BytesIO(b'wrong release')):
                with self.assertRaisesRegex(ValueError, 'SHA-256 mismatch'):
                    bundle.bundle()
            self.assertEqual(archive.read_bytes(), b'old release')
            self.assertFalse((bundle.ROOT/'dist/cloudflared/cloudflared').exists())
            with patch.object(bundle, 'urlopen', return_value=io.BytesIO(data)) as opened, \
                    patch.object(bundle, 'license_data', return_value=b'license'):
                binary = bundle.bundle()
                self.assertEqual(opened.call_args.args[0].full_url,
                    'https://github.com/cloudflare/cloudflared/releases/download/2026.12.2/' + name)
            self.assertEqual(archive.read_bytes(), data)
            self.assertEqual(binary.read_bytes(), data)
            self.assertEqual(json.loads((binary.parent/'version.json').read_text())['sha256'], digest)

            read_bytes = Path.read_bytes
            def replace_after_read(path):
                snapshot = read_bytes(path)
                if path == archive:
                    archive.write_bytes(b'replaced during build')
                return snapshot

            with patch.object(Path, 'read_bytes', replace_after_read), \
                    patch.object(bundle, 'urlopen', side_effect=AssertionError('unexpected download')):
                binary = bundle.bundle()
            self.assertEqual(archive.read_bytes(), b'replaced during build')
            self.assertEqual(binary.read_bytes(), data)

    def test_linux_timeout_uses_same_upstream_tag(self):
        item = {'name': 'LICENSE', 'encoding': 'base64', 'content': base64.b64encode(b'upstream license').decode()+'\n'}
        with patch.object(bundle.sys, 'platform', 'linux'), patch.object(bundle, 'urlopen', side_effect=[
                URLError('TLS timeout'), io.BytesIO(json.dumps(item).encode())]) as opened:
            self.assertEqual(bundle.license_data('2026.9.3', 'LICENSE'), b'upstream license')
            self.assertEqual(opened.call_args.args[0].full_url,
                'https://api.github.com/repos/cloudflare/cloudflared/contents/LICENSE?ref=2026.9.3')

    def test_other_platforms_do_not_use_linux_fallback(self):
        for platform in ('darwin', 'win32'):
            with patch.object(bundle.sys, 'platform', platform), patch.object(bundle, 'urlopen', side_effect=URLError('timeout')) as opened:
                with self.assertRaises(URLError): bundle.license_data('2026.9.3', 'LICENSE')
                self.assertEqual(opened.call_count, 1)

    def test_missing_notice_and_invalid_response_are_not_silently_replaced(self):
        with patch.object(bundle.sys, 'platform', 'linux'):
            with patch.object(bundle, 'urlopen', side_effect=HTTPError('https://fixture', 404, 'missing', {}, None)) as opened:
                with self.assertRaises(HTTPError): bundle.license_data('2026.9.3', 'NOTICE')
                self.assertEqual(opened.call_count, 1)
            for item in ({'name': 'wrong'}, {'name':'LICENSE','encoding':'base64','content':'invalid!'}):
                with patch.object(bundle, 'urlopen', side_effect=[URLError('timeout'), io.BytesIO(json.dumps(item).encode())]):
                    with self.assertRaises(ValueError): bundle.license_data('2026.9.3', 'LICENSE')
