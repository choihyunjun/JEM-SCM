"""로그인 검사를 거쳐야만 내보내는 파일의 보관 장소.

media 폴더는 웹 서버가 주소만 알면 누구에게나 내주므로, 회의 첨부처럼 권한을 따져야 하는 파일은
settings.PRIVATE_FILE_ROOT 아래에 두고 화면 함수가 권한을 확인한 뒤 내보낸다.
"""
import os

from django.conf import settings
from django.core.files.storage import FileSystemStorage


class PrivateStorage(FileSystemStorage):
    @property
    def base_location(self):
        return str(settings.PRIVATE_FILE_ROOT)

    @property
    def location(self):
        return os.path.abspath(self.base_location)

    @property
    def base_url(self):
        return None                      # 주소로 직접 여는 길은 없다

    def url(self, name):
        raise ValueError('이 파일은 주소로 직접 열 수 없습니다.')
