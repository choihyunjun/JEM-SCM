"""[업무포털] 회의 양식(거점 운영회의 방식): 안건별 추진 현황, 손익 참고자료, 다음 회의 소집.

- 추진 현황·손익·회의록은 그 회의를 볼 수 있는 내부 직원(참석자)이 보기 화면에서 함께 적는다(material/meeting_live.py).
  소집자가 회의록을 확정하면('회의록 완료') 확정을 풀 때까지 아무도 고치지 못한다. 그 뒤 [회의 종결]을 하면 관리자만 되돌린다.
- 손익 참고자료는 양식이 '경영점검회의'일 때만 쓴다. 금액은 원 단위 정수. 영업이익 = 매출 − (재료비+불량비+노무비+경비+판관비).
- [다음 회의 소집]은 일시를 받아 새 회의를 만들고, 끝나지 않은 안건과 '다음 회의 필수 보고 안건'을 새 회의의 안건으로 옮긴다.
  이때 지금 회의록은 확정된다. 옮긴 안건에는 지난 회의 후속업무가 '지난 회의 할 일' 줄(checks)로 들어가고,
  참석자가 줄마다 이번 결과와 상태(진행·완료·지연)를 적는다.
"""
import json
import re
from datetime import datetime

from django.contrib import messages
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from .models import Meeting, MeetingGuest, MeetingTopic

PNL_ITEMS = [('sales', '매출'), ('material', '재료비'), ('defect', '불량비'), ('labor', '노무비'), ('expense', '경비'), ('sga', '판관비')]
PNL_LIMIT = 10 ** 13
STATUS_PILL = {'': 'slate', 'DOING': 'amber', 'DONE': 'green', 'LATE': 'red'}
CHECK_STATES = [('', '-'), ('DOING', '진행'), ('DONE', '완료'), ('LATE', '지연')]
CHECK_LIMIT = 30
PLAN_LINE = re.compile(r'^(?P<text>.+?) \((?:(?P<owner>[^()]+?), )?(?P<due>\d{2}/\d{2})까지\)$')   # step_line()이 만든 한 줄


# ── 손익 참고자료 ──
def _amount(value):
    """'1,234,000' 같은 글이나 숫자 → 정수. 비었거나 숫자가 아니면 None."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        number = int(value)
    else:
        text = str(value).replace(',', '').replace(' ', '')
        if text in ('', '-'):
            return None
        try:
            number = int(float(text))
        except ValueError:
            return None
    return number if -PNL_LIMIT < number < PNL_LIMIT else None


def posted_pnl(raw):
    """작성 화면이 보낸 손익 숫자를 걸러 낸다. {항목: [예상실적, 확정실적]}"""
    try:
        data = json.loads(raw or '{}')
    except ValueError:
        data = {}
    if not isinstance(data, dict):
        data = {}
    kept = {}
    for key, _ in PNL_ITEMS:
        pair = data.get(key)
        pair = pair if isinstance(pair, list) and len(pair) == 2 else [None, None]
        kept[key] = [_amount(pair[0]), _amount(pair[1])]
    return kept


def _money(value):
    return '-' if value is None else f'{value:,}'


def _gap(expected, final):
    return None if expected is None or final is None else final - expected


def _pair(data, key):
    pair = data.get(key) if isinstance(data, dict) else None
    return [_amount(pair[0]), _amount(pair[1])] if isinstance(pair, list) and len(pair) == 2 else [None, None]


def pnl_view(meeting):
    """보기·인쇄·작성 화면용 손익 표. 숫자가 하나도 없으면 filled가 False다."""
    pairs = {key: _pair(meeting.pnl, key) for key, _ in PNL_ITEMS}
    sales = pairs['sales']
    profit = [None if sales[i] is None else sales[i] - sum(pairs[key][i] or 0 for key, _ in PNL_ITEMS[1:]) for i in range(2)]
    rate = [round(profit[i] / sales[i] * 100, 1) if profit[i] is not None and sales[i] else None for i in range(2)]

    def percent(value, unit='%'):
        return '-' if value is None else f'{value:.1f}{unit}'

    return {
        'filled': any(value is not None for pair in pairs.values() for value in pair),
        'rows': [{'key': key, 'label': label, 'expected': _money(pairs[key][0]), 'final': _money(pairs[key][1]),
                  'gap': _money(_gap(*pairs[key]))} for key, label in PNL_ITEMS],
        'profit': {'expected': _money(profit[0]), 'final': _money(profit[1]), 'gap': _money(_gap(*profit))},
        'rate': {'expected': percent(rate[0]), 'final': percent(rate[1]),
                 'gap': percent(None if None in rate else round(rate[1] - rate[0], 1), '%p')},
        'form': pairs,
    }


def period_text(meeting):
    """'2026-11' → '2026년 11월'"""
    try:
        month = datetime.strptime(meeting.pnl_period, '%Y-%m')
    except ValueError:
        return ''
    return f'{month.year}년 {month.month}월'


def clean_period(text):
    try:
        return datetime.strptime((text or '').strip(), '%Y-%m').strftime('%Y-%m')
    except ValueError:
        return ''


# ── 안건별 추진 현황 ──
def can_report(user, meeting):
    """보기 화면의 칸(추진 현황·손익·회의록·다음 회의 보고 안건)은 회의를 볼 수 있는 사람이 적는다. 확정되면 아무도 못 고친다."""
    from .meetings import can_view
    return meeting.status == 'PLANNED' and can_view(user, meeting)


def step_data(step):
    return {'text': step.text, 'due_date': step.due_date.isoformat() if step.due_date else '', 'owner': step.owner}


def check_row(row):
    """'지난 회의 할 일' 한 줄을 정해진 모양으로. 알 수 없는 상태는 비운다."""
    get = row.get if isinstance(row, dict) else (lambda key: '')
    state = str(get('state') or '')
    return {'text': str(get('text') or '').strip()[:500], 'due': str(get('due') or '').strip()[:10],
            'owner': str(get('owner') or '').strip()[:60], 'result': str(get('result') or '').strip()[:1000],
            'state': state if state in dict(CHECK_STATES) else ''}


def check_rows(topic):
    """이월 안건의 '지난 회의 할 일' 줄. 적어 둔 결과가 있으면 그것을, 없으면 추진 계획 글(지난 회의 후속업무)을 한 줄씩 나눈다."""
    if topic.checks:
        return [check_row(row) for row in topic.checks[:CHECK_LIMIT] if isinstance(row, dict)]
    if topic.source != 'CARRY':
        return []
    rows = []
    for line in (topic.plan or '').splitlines()[:CHECK_LIMIT]:
        line = line.strip()
        if not line:
            continue
        hit = PLAN_LINE.match(line)
        rows.append(check_row({'text': hit['text'], 'due': hit['due'], 'owner': hit['owner'] or ''} if hit else {'text': line}))
    return rows


def due_badge(steps, status, today=None):
    """안건 제목 줄에 붙일 일정: 후속업무 가운데 가장 이른 목표 일정. 이미 지났으면 '지남'으로 빨갛게. 완료한 안건은 없음."""
    dates = sorted(step.due_date for step in steps if step.due_date)
    if status == 'DONE' or not dates:
        return '', False
    first, today = dates[0], today or timezone.localdate()
    return (f'{first:%m/%d} 지남', True) if first < today else (f'다음 {first:%m/%d}', False)


def decorate_topics(topics):
    today = timezone.localdate()
    labels = dict(CHECK_STATES)
    for topic in topics:
        topic.pill = STATUS_PILL.get(topic.status, 'slate')
        topic.status_label = topic.get_status_display()
        topic.source_label = topic.get_source_display()
        topic.step_rows = list(topic.steps.all())                  # 후속업무 줄: 할 일 / 목표 일정 / 담당자
        for step in topic.step_rows:
            step.overdue = bool(step.due_date and step.due_date < today and topic.status != 'DONE')
        topic.check_list = check_rows(topic)                       # 지난 회의 할 일: 결과 / 상태
        for row in topic.check_list:
            row['pill'], row['label'] = STATUS_PILL.get(row['state'], 'slate'), labels[row['state']]
        topic.checks_filled = any(row['result'] or row['state'] for row in topic.check_list)
        topic.due_text, topic.due_late = due_badge(topic.step_rows, topic.status, today)
    return topics


def step_line(step):
    """다음 회의로 넘길 때 후속업무 한 줄을 글로: '할 일 (담당자, 12/24까지)'"""
    side = ', '.join(part for part in (step.owner, f'{step.due_date:%m/%d}까지' if step.due_date else '') if part)
    return f'{step.text} ({side})' if side and step.text else step.text or side


# ── 다음 회의 소집 ──
def carried_topics(meeting):
    """다음 회의로 넘길 안건: 끝나지 않은 안건(이월) 먼저, 그다음 필수 보고 안건. 제목이 같으면 한 번만."""
    rows, seen = [], set()
    for topic in meeting.topics.all():
        if topic.status == 'DONE' or topic.title in seen:
            continue
        seen.add(topic.title)
        # 후속업무 줄이 새 회의의 추진 계획이 되고, 줄마다 결과를 적는 '지난 회의 할 일'이 된다
        steps = list(topic.steps.all())
        rows.append({'title': topic.title, 'dept': topic.dept, 'source': 'CARRY',
                     'plan': '\n'.join(step_line(step) for step in steps) or topic.plan,
                     'checks': [check_row({'text': step.text, 'due': f'{step.due_date:%m/%d}' if step.due_date else '', 'owner': step.owner})
                                for step in steps if step.text or step.due_date or step.owner]})
    for item in meeting.followups.all():
        if item.title not in seen:
            seen.add(item.title)
            rows.append({'title': item.title, 'dept': item.dept, 'plan': '', 'source': 'MUST', 'checks': []})
    return rows


def chain_start(meeting):
    """이어진 회의 가운데 맨 처음 회의. (이전 회의를 거슬러 올라간다)"""
    seen = {meeting.pk}
    while meeting.previous_id and meeting.previous_id not in seen:
        seen.add(meeting.previous_id)
        meeting = meeting.previous
    return meeting


@require_POST
def _next(request, pk):
    from .meetings import can_manage
    meeting = get_object_or_404(Meeting, pk=pk)
    if not can_manage(request.user, meeting):
        messages.error(request, '소집자만 다음 회의를 소집할 수 있습니다.')
        return redirect('material:meeting_list')
    made = meeting.next_meetings.order_by('id').first()
    if made:                                                    # 두 번 눌러도 회의는 하나만 생긴다
        return redirect('material:meeting_detail', pk=made.pk)
    # 날짜와 시각을 따로 받는다. 시각을 비우면 지금 회의와 같은 시각(없으면 10시)으로 잡는다
    same_time = timezone.localtime(meeting.meeting_at).strftime('%H:%M') if meeting.meeting_at else '10:00'
    try:
        when = timezone.make_aware(datetime.strptime(
            f"{request.POST.get('meeting_date', '').strip()} {request.POST.get('meeting_time', '').strip() or same_time}", '%Y-%m-%d %H:%M'))
    except ValueError:
        when = None
    with transaction.atomic():
        rows = carried_topics(meeting)
        new = Meeting.objects.create(
            title=meeting.title, kind=meeting.kind, section=meeting.section, site=meeting.site, organizer=meeting.organizer, place=meeting.place, meeting_at=when,
            agenda='\n'.join(row['title'] for row in rows), other_attendees=meeting.other_attendees, extra_emails=meeting.extra_emails,
            author=request.user, previous=meeting)
        new.attendees.set(set(meeting.attendees.values_list('pk', flat=True)) | {request.user.pk})
        MeetingTopic.objects.bulk_create([MeetingTopic(meeting=new, order=i, **row) for i, row in enumerate(rows)])
        MeetingGuest.objects.bulk_create([MeetingGuest(meeting=new, order=g.order, company=g.company, name=g.name, title=g.title)
                                          for g in meeting.guests.all()])
        # 다음 회의를 소집하면 지금 회의록은 확정된다
        Meeting.objects.filter(pk=meeting.pk, status='PLANNED').update(status='DONE', body_writer=None, body_writer_at=None,
                                                                      body_writer_key='', body_writer_name='')
    messages.success(request, f'다음 회의를 만들고 안건 {len(rows)}건을 옮겼습니다. 이전 회의록은 확정했습니다.')
    return redirect('material:meeting_edit', pk=new.pk)


def meeting_next(request, pk):
    from .meetings import internal_required
    return internal_required(_next)(request, pk)
