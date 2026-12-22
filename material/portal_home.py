"""[업무포털] 메인 페이지: 사내 게시판형. 화면 틀(카드·표)은 SCM 대시보드와 같다.

- notices: 사내 공지사항 (material/portal_notice.py 에서 쓰고 고친다)
- week: 오늘부터 7일 동안의 내 일정 — 내가 쓰거나 참석하는 회의 + 내가 속한 공유캘린더 일정
- steps: 회의 안건 후속업무 가운데 담당자 칸에 내 이름이 적힌 것 (안건이 완료되지 않은 것만)
- minutes: 내가 쓰거나 참석한 회의 가운데 회의록이 끝난 것

회의는 작성자·참석자만 보는 자료라 관리자라도 '내 것'만 모은다. 한 칸의 집계가 실패해도 메인 페이지는 떠야 하므로 칸마다 따로 감싼다.
"""
import logging
from datetime import datetime, timedelta

from django.db.models import Q
from django.urls import reverse
from django.utils import timezone

from .meetings import person_name

logger = logging.getLogger(__name__)

WEEKDAYS = '월화수목금토일'
DAYS = 7


def _day(value, today):
    if value == today:
        return '오늘'
    if value == today + timedelta(days=1):
        return '내일'
    return f'{value.month}/{value.day} ({WEEKDAYS[value.weekday()]})'


def _mine(user):
    from .models import Meeting
    return Meeting.objects.filter(Q(author=user) | Q(attendees=user)).distinct()


def _notices(user, home):
    from .models import PortalNotice
    from .portal_notice import can_edit
    for notice in PortalNotice.objects.select_related('created_by', 'created_by__profile')[:8]:
        home['notices'].append({'notice': notice, 'writer': person_name(notice.created_by) if notice.created_by else '-',
                                'can_edit': can_edit(user, notice)})


def _week(user, today, home):
    start = timezone.make_aware(datetime(today.year, today.month, today.day))
    end = start + timedelta(days=DAYS)
    rows = []
    for meeting in _mine(user).filter(meeting_at__gte=start, meeting_at__lt=end).order_by('meeting_at')[:30]:
        when = timezone.localtime(meeting.meeting_at)
        rows.append((when.date(), f'{when:%H:%M}', meeting.title, '회의', reverse('material:meeting_detail', args=[meeting.pk])))
    from shared_calendar.models import SharedEvent
    last = today + timedelta(days=DAYS - 1)
    events = (SharedEvent.objects.filter(calendar__members=user, calendar__deleted_at__isnull=True, deleted_at__isnull=True,
                                         start_date__lte=last, end_date__gte=today)
              .select_related('calendar').distinct().order_by('start_date', 'start_time')[:30])
    for event in events:
        day = max(event.start_date, today)
        time = f'{event.start_time:%H:%M}' if event.start_time and day == event.start_date else '종일'
        rows.append((day, time, event.title, event.calendar.name, ''))
    rows.sort(key=lambda row: (row[0], row[1] == '종일', row[1]))
    home['week'] = [{'day': _day(day, today), 'today': day == today, 'time': time, 'title': title, 'kind': kind, 'url': url}
                    for day, time, title, kind, url in rows]


def _steps(user, today, home):
    from .models import MeetingTopicStep
    names = {name.strip() for name in (person_name(user), user.get_full_name(), user.username) if name and len(name.strip()) >= 2}
    if not names:
        return
    who = Q()
    for name in names:
        who |= Q(owner__icontains=name)
    steps = (MeetingTopicStep.objects.filter(who, topic__meeting__in=_mine(user)).exclude(topic__status='DONE')
             .select_related('topic__meeting').order_by('due_date', 'id'))
    rows = sorted(steps[:40], key=lambda step: (step.due_date is None, step.due_date))[:10]
    for step in rows:
        left = (step.due_date - today).days if step.due_date else None
        home['steps'].append({'text': step.text or step.topic.title, 'topic': step.topic.title, 'meeting': step.topic.meeting.title,
                              'due': f'{step.due_date.month}/{step.due_date.day}' if step.due_date else '-', 'left': left,
                              'late': -left if left is not None and left < 0 else 0,
                              'url': reverse('material:meeting_detail', args=[step.topic.meeting_id])})


def _minutes(user, home):
    for meeting in _mine(user).filter(status__in=('DONE', 'CLOSED')).order_by('-meeting_at', '-id')[:6]:
        when = timezone.localtime(meeting.meeting_at) if meeting.meeting_at else None
        home['minutes'].append({'title': meeting.title, 'day': f'{when.month}/{when.day}' if when else '-',
                                'closed': meeting.status == 'CLOSED', 'url': reverse('material:meeting_detail', args=[meeting.pk])})


def build(user, today):
    home = {'notices': [], 'week': [], 'steps': [], 'minutes': []}
    steps = (
        lambda: _notices(user, home),
        lambda: _week(user, today, home),
        lambda: _steps(user, today, home),
        lambda: _minutes(user, home),
    )
    for step in steps:
        try:
            step()
        except Exception:                                   # 한 칸의 집계가 실패해도 메인 페이지는 떠야 한다
            logger.exception('업무포털 메인: 한 칸을 만들지 못했습니다')
    return home

