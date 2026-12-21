"""GLOW 공유캘린더: 직원들이 각자의 GLOW 프로그램에서 함께 쓰는 달력을 이 서버에 보관한다.

SCM 화면에는 나오지 않는다(메뉴·화면·관리자 화면 모두 없음). GLOW가 `api.py`의 접속 창구로만 읽고 쓴다.
지운 달력과 일정은 바로 없애지 않고 지운 시각만 적어 둔다(실수로 지웠을 때 되살릴 수 있게).
"""
from django.contrib.auth.models import User
from django.db import models


class GlowToken(models.Model):
    """GLOW 한 대가 로그인하고 받은 접속 증표. 증표 자체는 저장하지 않고 지문(sha256)만 둔다."""
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='glow_tokens')
    key_hash = models.CharField(max_length=64, unique=True)
    device = models.CharField(max_length=100, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    last_used_at = models.DateTimeField(null=True, blank=True)


class SharedCalendar(models.Model):
    name = models.CharField(max_length=60)
    color = models.CharField(max_length=7, default='#3b82f6')
    owner = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='owned_shared_calendars')
    members = models.ManyToManyField(User, related_name='shared_calendars')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    deleted_at = models.DateTimeField(null=True, blank=True)


class SharedEvent(models.Model):
    calendar = models.ForeignKey(SharedCalendar, on_delete=models.CASCADE, related_name='events')
    title = models.CharField(max_length=200)
    start_date = models.DateField()
    end_date = models.DateField()
    start_time = models.TimeField(null=True, blank=True)   # 비어 있으면 하루 종일
    end_time = models.TimeField(null=True, blank=True)
    memo = models.TextField(blank=True)
    status = models.CharField(max_length=5, default='todo')   # todo 할 일 · doing 진행 중 · done 완료
    revision = models.PositiveIntegerField(default=1)      # 고칠 때마다 1씩 오른다. 두 사람이 같은 일정을 겹쳐 고치는 것을 막는다
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='+')
    updated_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    deleted_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [models.Index(fields=['calendar', 'start_date', 'end_date'])]
