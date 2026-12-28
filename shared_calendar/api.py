"""GLOW 공유캘린더 접속 창구. 화면은 없고, GLOW 프로그램이 JSON으로만 주고받는다.

- 로그인: SCM 아이디·비밀번호를 한 번 보내면 접속 증표를 내준다. 그 뒤로는 증표만 보낸다(비밀번호는 GLOW에 남지 않는다).
- 내부 직원 계정만 쓴다. 협력사 계정은 로그인도, 구성원 목록에도 나오지 않는다.
- 달력은 구성원에게만 보인다. 구성원이면 누구나 일정을 넣고 고치고 지운다. 달력 이름·색·구성원은 만든 사람만 바꾼다.
- 브라우저의 로그인 쿠키를 쓰지 않으므로 위조 요청 검사(CSRF)는 해당이 없다.
"""
import datetime
import hashlib
import json
import re
import secrets
from functools import wraps

from django.contrib.auth import authenticate
from django.contrib.auth.models import User
from django.core.cache import cache
from django.db import transaction
from django.db.models import Q
from django.http import JsonResponse
from django.http.response import HttpResponseBase
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt

from .models import GlowToken, SharedCalendar, SharedEvent

LOGIN_TRIES, LOGIN_WAIT = 5, 600          # 같은 아이디·같은 곳에서 5번 틀리면 10분 쉰다
MAX_RANGE_DAYS = 400
COLOR = re.compile(r'^#[0-9a-fA-F]{6}$')
TIME = re.compile(r'^([01]\d|2[0-3]):[0-5]\d$')


class Refused(Exception):
    def __init__(self, message, status=400, **extra):
        super().__init__(message)
        self.message, self.status, self.extra = message, status, extra


def _answer(data, status=200):
    response = JsonResponse(data, status=status, json_dumps_params={'ensure_ascii': False})
    response['Cache-Control'] = 'no-store'
    return response


def _internal(user):
    profile = getattr(user, 'profile', None)
    return user.is_active and (user.is_superuser or (profile is not None and profile.account_type == 'INTERNAL'))


def _name(user):
    if user is None:
        return ''
    profile = getattr(user, 'profile', None)
    return (profile and profile.display_name) or user.get_full_name() or user.username


def _person(user):
    profile = getattr(user, 'profile', None)
    return {'id': user.id, 'name': _name(user), 'department': (profile and profile.department) or ''}


def _hash(key):
    return hashlib.sha256(key.encode()).hexdigest()


def _body(request):
    try:
        data = json.loads(request.body.decode('utf-8') or '{}')
    except (ValueError, UnicodeDecodeError):
        raise Refused('요청 형식이 올바르지 않습니다.')
    if not isinstance(data, dict):
        raise Refused('요청 형식이 올바르지 않습니다.')
    return data


def _api(method='GET', login=True):
    """접속 증표를 확인하고, 거절 사유를 JSON으로 돌려준다."""
    def wrap(view):
        @csrf_exempt
        @wraps(view)
        def inner(request, *args, **kwargs):
            try:
                if request.method != method:
                    raise Refused('허용되지 않은 요청입니다.', 405)
                if login:
                    header = request.headers.get('Authorization', '')
                    token = GlowToken.objects.select_related('user', 'user__profile').filter(
                        key_hash=_hash(header[7:])).first() if header.startswith('Bearer ') and len(header) > 20 else None
                    if token is None or not _internal(token.user):
                        raise Refused('다시 로그인해 주세요.', 401)
                    now = timezone.now()
                    if token.last_used_at is None or now - token.last_used_at > datetime.timedelta(hours=1):
                        GlowToken.objects.filter(pk=token.pk).update(last_used_at=now)   # 볼 때마다 쓰지 않는다
                    request.glow_user, request.glow_token = token.user, token
                result = view(request, *args, **kwargs)
                return result if isinstance(result, HttpResponseBase) else _answer(result)   # 파일 내려받기는 그대로 보낸다
            except Refused as e:
                return _answer({'error': e.message, **e.extra}, e.status)
        return inner
    return wrap


# ---------------------------------------------------------------- 로그인
@_api('POST', login=False)
def login(request):
    data = _body(request)
    username, password = str(data.get('username') or '').strip(), str(data.get('password') or '')
    if not username or not password:
        raise Refused('아이디와 비밀번호를 입력해 주세요.')
    where = request.META.get('HTTP_X_FORWARDED_FOR', request.META.get('REMOTE_ADDR', '')).split(',')[0].strip()
    gate = 'glowcal-login:' + _hash(username.lower() + '|' + where)
    if (cache.get(gate) or 0) >= LOGIN_TRIES:
        raise Refused('로그인을 여러 번 틀렸습니다. 10분 뒤에 다시 해 주세요.', 429)
    user = authenticate(request, username=username, password=password)
    if user is None:
        cache.set(gate, (cache.get(gate) or 0) + 1, LOGIN_WAIT)
        raise Refused('아이디 또는 비밀번호가 맞지 않습니다.', 401)
    if not _internal(user):
        raise Refused('내부 직원 계정만 공유캘린더를 쓸 수 있습니다.', 403)
    cache.delete(gate)
    key = secrets.token_urlsafe(32)
    GlowToken.objects.create(user=user, key_hash=_hash(key), device=str(data.get('device') or '')[:100], last_used_at=timezone.now())
    return {'token': key, 'user': _person(user)}


@_api('POST')
def logout(request):
    request.glow_token.delete()
    return {'ok': True}


# ---------------------------------------------------------------- 보기
def _calendars(user):
    return SharedCalendar.objects.filter(members=user, deleted_at__isnull=True)


def _calendar_row(calendar, user):
    members = sorted((_person(m) for m in calendar.members.all()), key=lambda p: p['name'])
    return {'id': calendar.id, 'name': calendar.name, 'color': calendar.color, 'mine': calendar.owner_id == user.id,
            'owner': _name(calendar.owner), 'members': members}


def _time(value):
    return value.strftime('%H:%M') if value else ''


def _event_row(event):
    return {'id': event.id, 'calendar': event.calendar_id, 'title': event.title,
            'start': event.start_date.isoformat(), 'end': event.end_date.isoformat(),
            'startTime': _time(event.start_time), 'endTime': _time(event.end_time), 'memo': event.memo,
            'status': event.status, 'revision': event.revision, 'updatedBy': _name(event.updated_by),
            # 처음 넣은 사람. GLOW가 사람별로 막대 색을 나눌 때 쓴다(계정이 지워졌으면 0과 빈 이름).
            'createdById': event.created_by_id or 0, 'createdBy': _name(event.created_by),
            'updated': event.updated_at.isoformat() if event.updated_at else ''}


def _date(value, label):
    try:
        return datetime.date.fromisoformat(str(value))
    except ValueError:
        raise Refused(label + ' 날짜가 올바르지 않습니다.')


@_api('GET')
def state(request):
    """내 달력 전부와, 물어 온 기간에 걸친 일정."""
    user = request.glow_user
    start, end = _date(request.GET.get('from'), '시작'), _date(request.GET.get('to'), '끝')
    if end < start or (end - start).days > MAX_RANGE_DAYS:
        raise Refused('기간이 올바르지 않습니다.')
    calendars = list(_calendars(user).select_related('owner', 'owner__profile').prefetch_related('members', 'members__profile').order_by('name', 'id'))
    events = SharedEvent.objects.filter(calendar__in=calendars, deleted_at__isnull=True, start_date__lte=end, end_date__gte=start) \
        .select_related('updated_by', 'updated_by__profile', 'created_by', 'created_by__profile').order_by('start_date', 'start_time', 'id')
    return {'user': _person(user), 'calendars': [_calendar_row(c, user) for c in calendars], 'events': [_event_row(e) for e in events]}


@_api('GET')
def people(request):
    """구성원으로 고를 수 있는 내부 직원."""
    users = User.objects.filter(is_active=True, profile__account_type='INTERNAL').select_related('profile')
    return {'people': sorted((_person(u) for u in users), key=lambda p: p['name'])}


# ---------------------------------------------------------------- 달력
def _calendar_fields(data, user):
    name = str(data.get('name') or '').strip()
    if not name or len(name) > 60:
        raise Refused('달력 이름을 60자 안으로 입력해 주세요.')
    color = str(data.get('color') or '')
    if not COLOR.match(color):
        raise Refused('색이 올바르지 않습니다.')
    ids = data.get('members')
    if not isinstance(ids, list) or any(not isinstance(i, int) or isinstance(i, bool) for i in ids):
        raise Refused('구성원이 올바르지 않습니다.')
    members = list(User.objects.filter(id__in=ids, is_active=True, profile__account_type='INTERNAL'))
    if len(members) != len(set(ids)):
        raise Refused('구성원 중에 쓸 수 없는 계정이 있습니다.')
    if user not in members:
        members.append(user)          # 만든 사람은 늘 구성원이다
    return name, color.lower(), members


def _owned(user, pk):
    calendar = _calendars(user).filter(pk=pk).first()
    if calendar is None:
        raise Refused('달력을 찾을 수 없습니다.', 404)
    if calendar.owner_id != user.id:
        raise Refused('달력을 만든 사람만 바꿀 수 있습니다.', 403)
    return calendar


@_api('POST')
def calendar_create(request):
    user = request.glow_user
    name, color, members = _calendar_fields(_body(request), user)
    with transaction.atomic():
        calendar = SharedCalendar.objects.create(name=name, color=color, owner=user)
        calendar.members.set(members)
    return {'calendar': _calendar_row(calendar, user)}


@_api('POST')
def calendar_update(request, pk):
    user = request.glow_user
    calendar = _owned(user, pk)
    name, color, members = _calendar_fields(_body(request), user)
    with transaction.atomic():
        calendar.name, calendar.color = name, color
        calendar.save()
        calendar.members.set(members)
    return {'calendar': _calendar_row(calendar, user)}


@_api('POST')
def calendar_delete(request, pk):
    calendar = _owned(request.glow_user, pk)
    calendar.deleted_at = timezone.now()
    calendar.save(update_fields=['deleted_at', 'updated_at'])
    return {'ok': True}


@_api('POST')
def calendar_leave(request, pk):
    user = request.glow_user
    calendar = _calendars(user).filter(pk=pk).first()
    if calendar is None:
        raise Refused('달력을 찾을 수 없습니다.', 404)
    if calendar.owner_id == user.id:
        raise Refused('달력을 만든 사람은 나갈 수 없습니다. 달력을 지우거나 그대로 두세요.', 403)
    calendar.members.remove(user)
    return {'ok': True}


# ---------------------------------------------------------------- 일정
STATUSES = ('todo', 'doing', 'done')


def _clock(value, label):
    value = str(value or '')
    if not value:
        return None
    if not TIME.match(value):
        raise Refused(label + ' 시간이 올바르지 않습니다.')
    return datetime.time(int(value[:2]), int(value[3:]))


def _event_fields(data, user):
    calendar = _calendars(user).filter(pk=data.get('calendar') if isinstance(data.get('calendar'), int) else None).first()
    if calendar is None:
        raise Refused('달력을 찾을 수 없습니다.', 404)
    title = str(data.get('title') or '').strip()
    if not title or len(title) > 200:
        raise Refused('일정 제목을 200자 안으로 입력해 주세요.')
    start, end = _date(data.get('start'), '시작'), _date(data.get('end') or data.get('start'), '끝')
    if end < start:
        raise Refused('끝나는 날이 시작하는 날보다 앞섭니다.')
    start_time, end_time = _clock(data.get('startTime'), '시작'), _clock(data.get('endTime'), '끝')
    if end_time and not start_time:
        raise Refused('끝 시간을 넣으려면 시작 시간도 넣어 주세요.')
    if start_time and end_time and start == end and end_time < start_time:
        raise Refused('끝 시간이 시작 시간보다 앞섭니다.')
    memo = str(data.get('memo') or '')
    if len(memo) > 4000:
        raise Refused('메모는 4,000자 안으로 입력해 주세요.')
    fields = {'calendar': calendar, 'title': title, 'start_date': start, 'end_date': end,
              'start_time': start_time, 'end_time': end_time, 'memo': memo}
    # 상태를 모르는 예전 GLOW는 이 값을 보내지 않는다. 그때는 저장된 상태를 그대로 둔다(새 일정은 '할 일').
    if data.get('status') is not None:
        if data['status'] not in STATUSES:
            raise Refused('일정 상태가 올바르지 않습니다.')
        fields['status'] = data['status']
    return fields


def _event(user, pk):
    event = SharedEvent.objects.select_related('updated_by', 'updated_by__profile', 'created_by', 'created_by__profile').filter(
        pk=pk, deleted_at__isnull=True, calendar__in=_calendars(user)).first()
    if event is None:
        raise Refused('일정을 찾을 수 없습니다. 다른 사람이 지웠을 수 있습니다.', 404)
    return event


def _same_revision(event, data):
    if data.get('revision') != event.revision:
        raise Refused((_name(event.updated_by) or '다른 사람') + '님이 먼저 고쳤습니다. 바뀐 내용을 확인해 주세요.', 409, event=_event_row(event))


@_api('POST')
def event_create(request):
    user = request.glow_user
    event = SharedEvent.objects.create(created_by=user, updated_by=user, **_event_fields(_body(request), user))
    return {'event': _event_row(event)}


@_api('POST')
def event_update(request, pk):
    user = request.glow_user
    data = _body(request)
    with transaction.atomic():
        event = _event(user, pk)
        _same_revision(event, data)
        for field, value in _event_fields(data, user).items():
            setattr(event, field, value)
        event.revision += 1
        event.updated_by = user
        event.save()
    return {'event': _event_row(event)}


@_api('POST')
def event_delete(request, pk):
    user = request.glow_user
    data = _body(request)
    with transaction.atomic():
        event = _event(user, pk)
        _same_revision(event, data)
        event.deleted_at, event.updated_by = timezone.now(), user
        event.revision += 1
        event.save()
    return {'ok': True}
