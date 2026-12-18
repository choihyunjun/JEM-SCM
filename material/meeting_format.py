"""[업무포털] 회의 양식(거점 운영회의 방식): 안건별 추진 현황, 손익 참고자료, 다음 회의 소집.

- 추진 현황은 그 회의를 볼 수 있는 내부 직원(참석자)이 보기 화면에서 안건마다 적는다. 회의가 '회의록 완료'가 되면 작성자만 고친다.
- 손익 참고자료는 양식이 '손익거점회의'일 때만 쓴다. 금액은 원 단위 정수. 영업이익 = 매출 − (재료비+불량비+노무비+경비+판관비).
- [다음 회의 소집]은 새 회의를 만들고, 끝나지 않은 안건과 '다음 회의 필수 보고 안건'을 새 회의의 안건으로 옮긴다.
"""
import json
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
    """추진 현황은 회의를 볼 수 있는 사람이 적는다. 회의가 끝나면(회의록 완료) 작성자·관리자만."""
    from .meetings import can_manage, can_view
    return can_view(user, meeting) and (meeting.status != 'DONE' or can_manage(user, meeting))


def decorate_topics(topics):
    today = timezone.localdate()
    for topic in topics:
        topic.pill = STATUS_PILL.get(topic.status, 'slate')
        topic.status_label = topic.get_status_display()
        topic.source_label = topic.get_source_display()
        topic.overdue = bool(topic.due_date and topic.due_date < today and topic.status != 'DONE')
        topic.due_value = topic.due_date.isoformat() if topic.due_date else ''
    return topics


@require_POST
def _topic_report(request, pk):
    from .meetings import person_name
    topic = get_object_or_404(MeetingTopic.objects.select_related('meeting'), pk=pk)
    meeting = topic.meeting
    back = reverse('material:meeting_detail', args=[meeting.pk]) + f'#topic{topic.pk}'
    if not can_report(request.user, meeting):
        messages.error(request, '끝난 회의의 추진 현황은 작성자만 고칠 수 있습니다.' if meeting.status == 'DONE' else '참석자만 적을 수 있습니다.')
        return redirect(back if meeting.status == 'DONE' else 'material:meeting_list')
    topic.plan = request.POST.get('plan', '').strip()[:4000]
    topic.progress = request.POST.get('progress', '').strip()[:4000]
    topic.next_plan = request.POST.get('next_plan', '').strip()[:4000]
    topic.owner = request.POST.get('owner', '').strip()[:60]
    try:
        topic.due_date = datetime.strptime(request.POST.get('due_date', ''), '%Y-%m-%d').date()
    except ValueError:
        topic.due_date = None
    status = request.POST.get('status', '')
    topic.status = status if status in dict(MeetingTopic.STATUS_CHOICES) else ''
    topic.reported_by, topic.reported_at = person_name(request.user)[:60], timezone.now()
    topic.save()
    return redirect(back)


def meeting_topic_report(request, pk):
    from .meetings import internal_required          # meetings가 이 모듈을 쓰므로 여기서 불러온다
    return internal_required(_topic_report)(request, pk)


# ── 다음 회의 소집 ──
def carried_topics(meeting):
    """다음 회의로 넘길 안건: 끝나지 않은 안건(이월) 먼저, 그다음 필수 보고 안건. 제목이 같으면 한 번만."""
    rows, seen = [], set()
    for topic in meeting.topics.all():
        if topic.status == 'DONE' or topic.title in seen:
            continue
        seen.add(topic.title)
        rows.append({'title': topic.title, 'dept': topic.dept, 'plan': topic.next_plan or topic.plan,
                     'owner': topic.owner, 'due_date': topic.due_date, 'source': 'CARRY'})
    for item in meeting.followups.all():
        if item.title not in seen:
            seen.add(item.title)
            rows.append({'title': item.title, 'dept': item.dept, 'plan': '', 'owner': '', 'due_date': None, 'source': 'MUST'})
    return rows


@require_POST
def _next(request, pk):
    from .meetings import can_manage
    meeting = get_object_or_404(Meeting, pk=pk)
    if not can_manage(request.user, meeting):
        messages.error(request, '작성자만 다음 회의를 소집할 수 있습니다.')
        return redirect('material:meeting_list')
    made = meeting.next_meetings.order_by('id').first()
    if made:                                                    # 두 번 눌러도 회의는 하나만 생긴다
        return redirect('material:meeting_detail', pk=made.pk)
    with transaction.atomic():
        rows = carried_topics(meeting)
        new = Meeting.objects.create(
            title=meeting.title, kind=meeting.kind, site=meeting.site, organizer=meeting.organizer, place=meeting.place,
            agenda='\n'.join(row['title'] for row in rows), other_attendees=meeting.other_attendees, extra_emails=meeting.extra_emails,
            author=request.user, previous=meeting)
        new.attendees.set(set(meeting.attendees.values_list('pk', flat=True)) | {request.user.pk})
        MeetingTopic.objects.bulk_create([MeetingTopic(meeting=new, order=i, **row) for i, row in enumerate(rows)])
        MeetingGuest.objects.bulk_create([MeetingGuest(meeting=new, order=g.order, company=g.company, name=g.name, title=g.title)
                                          for g in meeting.guests.all()])
    messages.success(request, f'다음 회의를 만들고 안건 {len(rows)}건을 옮겼습니다. 일시를 정해 저장해 주세요.')
    return redirect('material:meeting_edit', pk=new.pk)


def meeting_next(request, pk):
    from .meetings import internal_required
    return internal_required(_next)(request, pk)
