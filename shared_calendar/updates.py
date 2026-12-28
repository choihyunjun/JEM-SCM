"""GLOW 자동 업데이트 창구. 새 판 GLOW를 이 서버에 올려 두면, 직원들의 GLOW가 물어보고 내려받는다.

- 새 판은 저장소가 아니라 서버의 폴더(`settings.GLOW_RELEASE_DIR`, 기본 `glow_releases/`)에 둔다.
  그 폴더의 `latest.json`이 지금 나눠 줄 판을 가리킨다:
  {"version": "1.10.98", "file": "glow-1.10.98.glowpkg", "sha256": "...", "size": 123, "launcher": "1.8.6", "notes": "바뀐 점"}
- 공유캘린더와 같은 접속 증표로만 받는다(내부 직원 계정만).
- GLOW는 받은 파일의 지문(sha256)이 여기서 알려 준 것과 같을 때만 적용한다.
"""
import json
import re
from pathlib import Path

from django.conf import settings
from django.http import FileResponse

from .api import Refused, _api

VERSION = re.compile(r'^\d+\.\d+\.\d+$')
FILE_NAME = re.compile(r'^glow-\d+\.\d+\.\d+\.glowpkg$')


def _folder():
    return Path(getattr(settings, 'GLOW_RELEASE_DIR', Path(settings.BASE_DIR) / 'glow_releases'))


def _latest():
    """올려 둔 새 판. 없거나 어긋나 있으면 None (그때 GLOW는 '새 판 없음'으로 본다)."""
    try:
        info = json.loads((_folder() / 'latest.json').read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    if not isinstance(info, dict) or not VERSION.match(str(info.get('version', ''))) or not FILE_NAME.match(str(info.get('file', ''))):
        return None
    package = _folder() / info['file']
    if not package.is_file() or package.stat().st_size != info.get('size') or not re.match(r'^[0-9a-f]{64}$', str(info.get('sha256', ''))):
        return None
    return info, package


@_api('GET')
def latest(request):
    found = _latest()
    if found is None:
        return {'version': ''}
    info, _ = found
    return {'version': info['version'], 'sha256': info['sha256'], 'size': info['size'],
            'launcher': str(info.get('launcher') or ''), 'notes': str(info.get('notes') or '')[:2000]}


@_api('GET')
def download(request):
    found = _latest()
    if found is None:
        raise Refused('올려 둔 새 판이 없습니다.', 404)
    info, package = found
    return FileResponse(package.open('rb'), as_attachment=True, filename=info['file'], content_type='application/octet-stream')

