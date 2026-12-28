"""GLOW 자동 업데이트 창구: 올려 둔 새 판 알려 주기, 내부 직원에게만 내려 주기, 어긋난 올림은 없는 것으로 보기."""
import hashlib
import json
import shutil
import tempfile
from pathlib import Path

from django.core.cache import cache
from django.test import TestCase, override_settings

from .test_api import person


class GlowUpdateTests(TestCase):
    def setUp(self):
        cache.clear()
        self.folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.folder, ignore_errors=True)
        override = override_settings(GLOW_RELEASE_DIR=self.folder)
        override.enable()
        self.addCleanup(override.disable)
        self.kim = person('kim', name='김대리')
        self.vendor = person('vendor', 'VENDOR', '협력사')

    def token(self, username):
        response = self.client.post('/glow/api/login/', json.dumps({'username': username, 'password': 'pw-' + username}),
                                    content_type='application/json')
        return response.json().get('token', '')

    def get(self, path, token):
        return self.client.get('/glow/api/' + path, HTTP_AUTHORIZATION='Bearer ' + token)

    def publish(self, version='1.10.98', body=b'package bytes', **change):
        name = 'glow-' + version + '.glowpkg'
        (self.folder / name).write_bytes(body)
        info = {'version': version, 'file': name, 'sha256': hashlib.sha256(body).hexdigest(), 'size': len(body),
                'launcher': '1.8.6', 'notes': '공유캘린더 고침', **change}
        (self.folder / 'latest.json').write_text(json.dumps(info), encoding='utf-8')
        return info

    def test_nothing_published_means_no_new_version(self):
        self.assertEqual(self.get('update/', self.token('kim')).json(), {'version': ''})
        self.assertEqual(self.get('update/download/', self.token('kim')).status_code, 404)

    def test_a_published_version_is_told_and_handed_out_to_staff(self):
        info = self.publish()
        token = self.token('kim')
        told = self.get('update/', token).json()
        self.assertEqual(told, {'version': '1.10.98', 'sha256': info['sha256'], 'size': info['size'], 'launcher': '1.8.6', 'notes': '공유캘린더 고침'})
        response = self.get('update/download/', token)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(b''.join(response.streaming_content), b'package bytes')

    def test_without_a_staff_pass_nothing_is_told_or_handed_out(self):
        self.publish()
        for token in ('', 'made-up-token-0123456789', self.token('vendor')):
            self.assertEqual(self.get('update/', token).status_code, 401, token)
            self.assertEqual(self.get('update/download/', token).status_code, 401, token)

    def test_a_publication_that_does_not_add_up_counts_as_none(self):
        token = self.token('kim')
        for broken in ({'size': 3}, {'sha256': 'abc'}, {'file': '../db.sqlite3'}, {'version': 'latest'}):
            self.publish(**broken)
            self.assertEqual(self.get('update/', token).json(), {'version': ''}, broken)
            self.assertEqual(self.get('update/download/', token).status_code, 404, broken)
