"""[업무포털] 회의 보기 화면에서 함께 쓰기: 저장 단추 없이 고치는 대로 저장하고, 다른 참석자 화면에 몇 초 안에 반영한다.

- 화면은 몇 초마다 live()로 지금 내용을 받아, 자기가 붙잡고 있지 않은 칸을 바꿔 그린다.
- 칸 하나를 고칠 때마다 live_save()로 그 칸만 보낸다(안건 추진 현황의 칸, 손익 숫자 한 칸, 다음 회의 보고 안건 목록).
- 회의록은 통짜 글이라 한 번에 한 사람만 쓴다. 쓰는 사람이 WRITER_SECONDS 동안 고치지 않거나 칸을 떠나면 다음 사람이 이어 쓴다.
- 작성자가 [회의록 확정]을 누르면(상태 '회의록 완료') 아무도 고칠 수 없다. 작성자가 확정을 풀면 다시 고칠 수 있다.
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
from .models import Meeting, MeetingFollowup, MeetingImage, MeetingTopic

WRITER_SECONDS = 20
TOPIC_TEXTS = ('plan', 'progress', 'next_plan')


def writer_of(meeting):
    """지금 회의록을 쓰고 있는 사람. 없거나 시간이 지났으면 None."""
    if meeting.body_writer_id and meeting.body_writer_at and meeting.body_writer_at >= timezone.now() - timedelta(seconds=WRITER_SECONDS):
        return meeting.body_writer
    return None


def state(request, meeting, have_rev=None):
    """화면이 받아 가는 지금 내용. have_rev가 지금 회의록 번호와 같으면 회의록 글은 빼고 보낸다."""
    from .meetings import person_name
    writer = writer_of(meeting)
    body = {'rev': meeting.body_rev, 'writer': person_name(writer) if writer else '', 'mine': bool(writer and writer.pk == request.user.pk)}
    if have_rev != meeting.body_rev:
        body['html'] = meeting.body
    return {
        'locked': meeting.status == 'DONE',
        'topics': [{'id': t.pk, 'plan': t.plan, 'progress': t.progress, 'next_plan': t.next_plan, 'owner': t.owner, 'status': t.status,
                    'due_date': t.due_date.isoformat() if t.due_date else '',
                    'by': f'{t.reported_by} · {timezone.localtime(t.reported_at):%m/%d %H:%M}' if t.reported_at else ''}
                   for t in meeting.topics.all()],
        'pnl': meeting_format.pnl_view(meeting)['form'],
        'followups': [{'title': f.title, 'dept': f.dept} for f in meeting.followups.all()],
        'body': body,
    }


def _rev(request):
    text = request.GET.get('rev', request.POST.get('rev', ''))
    return int(text) if text.isdigit() else None


def _live(request, meeting):
    return JsonResponse(state(request, meeting, _rev(request)))


def _take_body(meeting, user):
    """회의록을 쓸 차례를 잡는다. 다른 사람이 쓰고 있으면 False."""
    free = Q(body_writer__isnull=True) | Q(body_writer=user) | Q(body_writer_at__isnull=True) | Q(
        body_writer_at__lt=timezone.now() - timedelta(seconds=WRITER_SECONDS))
    return bool(Meeting.objects.filter(pk=meeting.pk).filter(free).update(body_writer=user, body_writer_at=timezone.now()))


def _save_topic(request, meeting):
    from .meetings import person_name
    field, value = request.POST.get('field', ''), request.POST.get('value', '')
    if field in TOPIC_TEXTS:
        value = value.strip()[:4000]
    elif field == 'owner':
        value = value.strip()[:60]
    elif field == 'status':
        value = value if value in dict(MeetingTopic.STATUS_CHOICES) else ''
    elif field == 'due_date':
        try:
            value = datetime.strptime(value, '%Y-%m-%d').date()
        except ValueError:
            value = None
    else:
        return False
    topic_id = request.POST.get('id', '')
    return bool(topic_id.isdigit() and MeetingTopic.objects.filter(pk=int(topic_id), meeting=meeting).update(
        **{field: value}, reported_by=person_name(request.user)[:60], reported_at=timezone.now()))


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


def _save_body(request, meeting):
    from .meetings import body_image_ids, clean_html
    if not _take_body(meeting, request.user):
        return False
    body = clean_html(request.POST.get('html', ''))
    Meeting.objects.filter(pk=meeting.pk).update(body=body, body_rev=F('body_rev') + 1, updated_at=timezone.now())
    MeetingImage.objects.filter(pk__in=body_image_ids(body), meeting__isnull=True, uploaded_by=request.user).update(meeting=meeting)
    return True


@require_POST
def _live_save(request, meeting):
    if not meeting_format.can_report(request.user, meeting):
        return JsonResponse({'ok': False, **state(request, meeting)}, status=403)
    what = request.POST.get('what', '')
    try:
        if what == 'topic':
            done = _save_topic(request, meeting)
        elif what == 'pnl':
            done = _save_pnl(request, meeting)
        elif what == 'followups':
            done = _save_followups(request, meeting)
        elif what == 'body':
            done = _save_body(request, meeting)
        elif what == 'body_release':                               # 칸을 떠났다: 다음 사람이 바로 쓸 수 있게 놓는다
            done = bool(Meeting.objects.filter(pk=meeting.pk, body_writer=request.user).update(body_writer=None, body_writer_at=None)) or True
        else:
            done = False
    except ValueError:
        done = False
    meeting = Meeting.objects.select_related('body_writer', 'body_writer__profile').get(pk=meeting.pk)
    # 방금 내가 보낸 회의록은 다시 받을 필요가 없다. 남이 쓰는 중이라 못 넣었으면 그 사람 글을 받아 간다
    have = meeting.body_rev if what == 'body' and done else _rev(request)
    return JsonResponse({'ok': bool(done), **state(request, meeting, have)})


@require_POST
def _close(request, meeting, done):
    from .meetings import can_manage
    if not can_manage(request.user, meeting):
        messages.error(request, '작성자만 회의록을 확정하거나 확정을 풀 수 있습니다.')
    else:
        Meeting.objects.filter(pk=meeting.pk).update(status='DONE' if done else 'PLANNED', body_writer=None, body_writer_at=None)
        messages.success(request, '회의록을 확정했습니다. 이제 아무도 고칠 수 없습니다.' if done else '확정을 풀었습니다. 참석자가 다시 고칠 수 있습니다.')
    return redirect('material:meeting_detail', pk=meeting.pk)


def _viewers(view, **more):
    def inner(request, pk):
        from .meetings import for_viewers                         # meetings가 이 모듈을 쓰므로 여기서 불러온다
        return for_viewers(lambda request, meeting: view(request, meeting, **more))(request, pk)
    return inner


meeting_live = _viewers(_live)
meeting_live_save = _viewers(_live_save)
meeting_close = _viewers(_close, done=True)
meeting_reopen = _viewers(_close, done=False)
