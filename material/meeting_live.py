"""[업무포털] 회의 보기 화면에서 함께 쓰기: 저장 단추 없이 고치는 대로 저장하고, 다른 참석자 화면에 몇 초 안에 반영한다.

- 화면은 몇 초마다 live()로 지금 내용을 받아, 자기가 붙잡고 있지 않은 칸을 바꿔 그린다.
- 칸 하나를 고칠 때마다 live_save()로 그 칸만 보낸다(안건 추진 현황의 칸, 안건의 후속업무 줄 목록, 손익 숫자 한 칸, 다음 회의 보고 안건 목록).
  안건 자체도 보기 화면에서 하나씩 더 올린다(topic_add). 안건 목록이 바뀌면 다른 사람 화면은 손대고 있지 않을 때 새로 받는다.
- 회의록은 통짜 글이라 한 번에 한 사람만 쓴다. 쓰는 사람이 WRITER_SECONDS 동안 고치지 않거나 칸을 떠나면 다음 사람이 이어 쓴다.
  쓰는 사람은 [작성 완료]로 차례를 넘긴다. 비회원 링크로 들어온 사람도 회의록은 쓴다(material/meeting_guest.py).
- 소집자가 [회의록 확정]을 누르면(상태 '회의록 완료') 아무도 고칠 수 없다. 소집자가 확정을 풀면 다시 고칠 수 있다.
- 확정한 회의를 소집자가 [회의 종결]하면(상태 '종결') 관리자만 종결을 풀 수 있다.
"""
import json
from datetime import datetime, timedelta

from django.contrib import messages
from django.db import transaction
from django.db.models import F, Q
from django.http import JsonResponse
from django.shortcuts import redirect
from django.utils import timezone
from django.views.decorators.http import require_POST

from . import meeting_format, meeting_items
from .models import Meeting, MeetingFollowup, MeetingImage, MeetingTopic, MeetingTopicStep

WRITER_SECONDS = 20
TOPIC_TEXTS = ('plan', 'progress')
STEP_LIMIT = 30


def user_key(user):
    return f'u{user.pk}'


def writer_of(meeting):
    """지금 회의록을 쓰고 있는 사람의 (표, 이름). 없거나 시간이 지났으면 ('', '')."""
    if meeting.body_writer_key and meeting.body_writer_at and meeting.body_writer_at >= timezone.now() - timedelta(seconds=WRITER_SECONDS):
        return meeting.body_writer_key, meeting.body_writer_name
    return '', ''


def state(meeting, key, have_rev=None, shown=None):
    """화면이 받아 가는 지금 내용. have_rev가 지금 회의록 번호와 같으면 회의록 글은 빼고 보낸다. shown은 회의록 글을 보여 줄 모양으로 바꾸는 함수."""
    writer_key, writer_name = writer_of(meeting)
    body = {'rev': meeting.body_rev, 'writer': writer_name, 'mine': bool(writer_key and writer_key == key)}
    if have_rev != meeting.body_rev:
        body['html'] = shown(meeting.body) if shown else meeting.body
    return {
        'locked': meeting.status != 'PLANNED',
        'topics': [{'id': t.pk, 'plan': t.plan, 'progress': t.progress, 'status': t.status,
                    'steps': [meeting_format.step_data(step) for step in t.steps.all()],
                    'checks': meeting_format.check_rows(t),
                    'by': f'{t.reported_by} · {timezone.localtime(t.reported_at):%m/%d %H:%M}' if t.reported_at else ''}
                   for t in meeting.topics.prefetch_related('steps')],
        'pnl': meeting_format.pnl_view(meeting)['form'],
        'followups': [{'title': f.title, 'dept': f.dept} for f in meeting.followups.all()],
        'body': body,
    }


def _rev(request):
    text = request.GET.get('rev', request.POST.get('rev', ''))
    return int(text) if text.isdigit() else None


def _live(request, meeting):
    return JsonResponse(state(meeting, user_key(request.user), _rev(request)))


def _take_body(meeting, key, name, user=None):
    """회의록을 쓸 차례를 잡는다. 다른 사람이 쓰고 있으면 False."""
    free = Q(body_writer_key='') | Q(body_writer_key=key) | Q(body_writer_at__isnull=True) | Q(
        body_writer_at__lt=timezone.now() - timedelta(seconds=WRITER_SECONDS))
    return bool(Meeting.objects.filter(pk=meeting.pk).filter(free).update(
        body_writer=user, body_writer_key=key, body_writer_name=name[:60], body_writer_at=timezone.now()))


def save_body(meeting, key, name, html, user=None):
    """차례를 잡고 회의록을 저장한다. 다른 사람이 쓰는 중이면 False."""
    from .meetings import body_image_ids, clean_html
    if not _take_body(meeting, key, name, user):
        return False
    body = clean_html(html)
    Meeting.objects.filter(pk=meeting.pk).update(body=body, body_rev=F('body_rev') + 1, updated_at=timezone.now())
    if user:
        MeetingImage.objects.filter(pk__in=body_image_ids(body), meeting__isnull=True, uploaded_by=user).update(meeting=meeting)
    return True


def release_body(meeting, key):
    """[작성 완료]: 다음 사람이 바로 쓸 수 있게 차례를 놓는다."""
    Meeting.objects.filter(pk=meeting.pk, body_writer_key=key).update(body_writer=None, body_writer_at=None, body_writer_key='', body_writer_name='')
    return True


def _save_topic(request, meeting):
    from .meetings import person_name
    field, value = request.POST.get('field', ''), request.POST.get('value', '')
    if field in TOPIC_TEXTS:
        value = value.strip()[:4000]
    elif field == 'status':
        value = value if value in dict(MeetingTopic.STATUS_CHOICES) else ''
    else:
        return False
    topic_id = request.POST.get('id', '')
    topic = MeetingTopic.objects.filter(pk=int(topic_id), meeting=meeting).first() if topic_id.isdigit() else None
    if not topic:
        return False
    with transaction.atomic():
        MeetingTopic.objects.filter(pk=topic.pk).update(**{field: value}, reported_by=person_name(request.user)[:60], reported_at=timezone.now())
        if field == 'status':
            status_back(meeting, topic.title, value)
    return True


def status_back(meeting, title, status):
    """최근 회의에서 바꾼 안건 상태를 이전 회의들의 같은 안건(제목이 같은 안건)에도 넣는다.
    이전 회의를 거슬러 올라가다 그 안건이 없는 회의가 나오면 멈춘다. 확정·종결한 이전 회의도 상태는 바꾼다(사용자 결정 2026-12-22)."""
    seen, earlier = {meeting.pk}, meeting.previous
    while earlier and earlier.pk not in seen:
        seen.add(earlier.pk)
        if not MeetingTopic.objects.filter(meeting=earlier, title=title).update(status=status):
            break
        earlier = earlier.previous


def _add_topic(request, meeting):
    """보기 화면에서 안건을 하나 더 올린다(맨 뒤). 소집 메일·찾기에 쓰는 안건 글에도 한 줄 붙인다."""
    from .meetings import person_name
    title, dept = request.POST.get('title', '').strip()[:200], request.POST.get('dept', '').strip()[:60]
    if not title:
        return False
    with transaction.atomic():
        last = meeting.topics.order_by('-order').values_list('order', flat=True).first()
        MeetingTopic.objects.create(meeting=meeting, order=0 if last is None else last + 1, title=title, dept=dept,
                                    reported_by=person_name(request.user)[:60], reported_at=timezone.now())
        agenda = '\n'.join(line for line in ((meeting.agenda or '').strip(), title) if line)
        Meeting.objects.filter(pk=meeting.pk).update(agenda=agenda, updated_at=timezone.now())
    return True


def _save_checks(request, meeting):
    """이월 안건의 '지난 회의 할 일' 줄마다 결과·상태를 통째로 바꾼다. 할 일 글은 지난 회의에서 온 그대로 둔다."""
    from .meetings import person_name
    topic_id, rows = request.POST.get('id', ''), json.loads(request.POST.get('rows') or '[]')
    topic = MeetingTopic.objects.filter(pk=int(topic_id), meeting=meeting).first() if topic_id.isdigit() else None
    if not topic or not isinstance(rows, list):
        return False
    base = meeting_format.check_rows(topic)
    if len(rows) != len(base):                                     # 줄 수가 다르면 다른 사람이 바꾼 뒤다: 받지 않는다
        return False
    kept = [{**old, 'result': meeting_format.check_row(new)['result'], 'state': meeting_format.check_row(new)['state']}
            for old, new in zip(base, rows)]
    MeetingTopic.objects.filter(pk=topic.pk).update(checks=kept, reported_by=person_name(request.user)[:60], reported_at=timezone.now())
    return True


def _save_steps(request, meeting):
    """안건의 후속업무 줄(할 일 / 목표 일정 / 담당자)을 통째로 바꾼다. 셋 다 빈 줄은 버린다."""
    from .meetings import person_name
    topic_id, rows = request.POST.get('id', ''), json.loads(request.POST.get('rows') or '[]')
    topic = MeetingTopic.objects.filter(pk=int(topic_id), meeting=meeting).first() if topic_id.isdigit() else None
    if not topic or not isinstance(rows, list):
        return False
    kept = []
    for row in rows[:STEP_LIMIT]:
        if not isinstance(row, dict):
            continue
        try:
            due = datetime.strptime(str(row.get('due_date') or ''), '%Y-%m-%d').date()
        except ValueError:
            due = None
        text, owner = str(row.get('text') or '').strip()[:2000], str(row.get('owner') or '').strip()[:60]
        if text or due or owner:
            kept.append(MeetingTopicStep(topic=topic, order=len(kept), text=text, due_date=due, owner=owner))
    with transaction.atomic():
        topic.steps.all().delete()
        MeetingTopicStep.objects.bulk_create(kept)
        MeetingTopic.objects.filter(pk=topic.pk).update(reported_by=person_name(request.user)[:60], reported_at=timezone.now())
    return True


def _save_pnl(request, meeting):
    key, col = request.POST.get('key', ''), request.POST.get('col', '')
    if key not in dict(meeting_format.PNL_ITEMS) or col not in ('0', '1'):
        return False
    with transaction.atomic():
        fresh = Meeting.objects.select_for_update().get(pk=meeting.pk)
        pairs = meeting_format.pnl_view(fresh)['form']
        pairs[key][int(col)] = meeting_format.posted_pnl(json.dumps({key: [request.POST.get('value', ''), None]}))[key][0]
        Meeting.objects.filter(pk=meeting.pk).update(pnl=pairs)
    return True


def _save_followups(request, meeting):
    rows = meeting_items.posted_rows(json.dumps({'followups': json.loads(request.POST.get('rows') or '[]')}))['followups']
    with transaction.atomic():
        meeting.followups.all().delete()
        MeetingFollowup.objects.bulk_create([MeetingFollowup(meeting=meeting, order=i, **row) for i, row in enumerate(rows)])
    return True


@require_POST
def _live_save(request, meeting):
    if not meeting_format.can_report(request.user, meeting):
        return JsonResponse({'ok': False, **state(meeting, user_key(request.user))}, status=403)
    what = request.POST.get('what', '')
    try:
        if what == 'topic':
            done = _save_topic(request, meeting)
        elif what == 'topic_add':
            done = _add_topic(request, meeting)
        elif what == 'steps':
            done = _save_steps(request, meeting)
        elif what == 'checks':
            done = _save_checks(request, meeting)
        elif what == 'pnl':
            done = _save_pnl(request, meeting)
        elif what == 'followups':
            done = _save_followups(request, meeting)
        elif what == 'body':
            from .meetings import person_name
            done = save_body(meeting, user_key(request.user), person_name(request.user), request.POST.get('html', ''), request.user)
        elif what == 'body_release':
            done = release_body(meeting, user_key(request.user))
        else:
            done = False
    except ValueError:
        done = False
    meeting = Meeting.objects.get(pk=meeting.pk)
    # 방금 내가 보낸 회의록은 다시 받을 필요가 없다. 남이 쓰는 중이라 못 넣었으면 그 사람 글을 받아 간다
    have = meeting.body_rev if what == 'body' and done else _rev(request)
    return JsonResponse({'ok': bool(done), **state(meeting, user_key(request.user), have)})


# 상태 바꾸기: (지금 상태, 바꿀 상태, 관리자만, 알림 글)
STEPS = {
    'close': ('PLANNED', 'DONE', False, '회의록을 확정했습니다. 이제 아무도 고칠 수 없습니다.'),
    'reopen': ('DONE', 'PLANNED', False, '확정을 풀었습니다. 참석자가 다시 고칠 수 있습니다.'),
    'end': ('DONE', 'CLOSED', False, '회의를 종결했습니다. 관리자만 종결을 풀 수 있습니다.'),
    'unend': ('CLOSED', 'DONE', True, '종결을 풀었습니다.'),
}


@require_POST
def _step(request, meeting, step):
    from .meetings import can_manage
    before, after, admin_only, done_text = STEPS[step]
    if admin_only and not request.user.is_superuser:
        messages.error(request, '종결한 회의는 관리자만 되돌릴 수 있습니다.')
    elif not can_manage(request.user, meeting):
        messages.error(request, '소집자만 할 수 있습니다.')
    elif Meeting.objects.filter(pk=meeting.pk, status=before).update(
            status=after, body_writer=None, body_writer_at=None, body_writer_key='', body_writer_name=''):
        messages.success(request, done_text)
    return redirect('material:meeting_detail', pk=meeting.pk)


def _viewers(view, **more):
    def inner(request, pk):
        from .meetings import for_viewers                         # meetings가 이 모듈을 쓰므로 여기서 불러온다
        return for_viewers(lambda request, meeting: view(request, meeting, **more))(request, pk)
    return inner


meeting_live = _viewers(_live)
meeting_live_save = _viewers(_live_save)
meeting_close = _viewers(_step, step='close')
meeting_reopen = _viewers(_step, step='reopen')
meeting_end = _viewers(_step, step='end')
meeting_unend = _viewers(_step, step='unend')
