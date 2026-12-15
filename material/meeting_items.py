"""[업무포털] 회의록의 칸: 안건별 논의, 결정 사항, 할 일.

작성 화면은 세 가지를 한 덩어리(JSON)로 보내고, 여기서 걸러서 저장한다.
할 일은 담당자·기한·완료 여부를 따로 갖고 있어 보기 화면과 「내 할 일」에서 바로 완료 처리한다.
"""
import json
from datetime import datetime

from django.contrib import messages
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from .models import MeetingDecision, MeetingGuest, MeetingTask, MeetingTopic

MAX_ROWS = 60


def _text(value, limit):
    return str(value or '').strip()[:limit]


def posted_rows(raw):
    """작성 화면이 보낸 칸 내용을 걸러 낸다. 빈 줄은 버린다. 알 수 없는 모양이면 빈 것으로 본다."""
    try:
        data = json.loads(raw or '{}')
    except ValueError:
        data = {}
    if not isinstance(data, dict):
        data = {}

    def listed(name):
        rows = data.get(name)
        return rows[:MAX_ROWS] if isinstance(rows, list) else []

    topics = []
    for row in listed('topics'):
        if not isinstance(row, dict):
            continue
        title, notes = _text(row.get('title'), 200), str(row.get('notes') or '').strip()[:8000]
        if title or notes:
            topics.append({'title': title or '(제목 없음)', 'notes': notes})
    decisions = [text for text in (_text(row, 300) for row in listed('decisions') if not isinstance(row, (dict, list))) if text]
    tasks = []
    for row in listed('tasks'):
        if not isinstance(row, dict):
            continue
        text = _text(row.get('text'), 300)
        if not text:
            continue
        due = _text(row.get('due'), 10)
        try:
            datetime.strptime(due, '%Y-%m-%d')
        except ValueError:
            due = ''
        tasks.append({
            'id': row.get('id') if isinstance(row.get('id'), int) else None,
            'text': text,
            'assignee_id': row.get('assignee_id') if isinstance(row.get('assignee_id'), int) else None,
            'assignee_name': _text(row.get('assignee_name'), 60),
            'due': due, 'done': bool(row.get('done')),
        })
    guests = []
    for row in listed('guests'):
        if not isinstance(row, dict):
            continue
        guest = {'company': _text(row.get('company'), 60), 'name': _text(row.get('name'), 40), 'title': _text(row.get('title'), 40)}
        if guest['company'] or guest['name']:
            guests.append(guest)
    return {'topics': topics, 'decisions': decisions, 'tasks': tasks, 'guests': guests}


def guest_label(guest):
    """'홍길동 부장 (경신)' 모양. guest는 dict나 MeetingGuest."""
    get = guest.get if isinstance(guest, dict) else lambda key: getattr(guest, key)
    who = ' '.join(part for part in (get('name'), get('title')) if part)
    if who and get('company'):
        return f"{who} ({get('company')})"
    return who or get('company')


def guest_text(rows):
    """메일·인쇄에 쓰는 외부 참석자 글."""
    return ', '.join(guest_label(guest) for guest in rows['guests'])[:1000]


def agenda_text(rows):
    """소집 메일·찾기에 쓰는 안건 글: 안건 제목을 한 줄씩."""
    return '\n'.join(topic['title'] for topic in rows['topics'])


def save_rows(meeting, rows, user, staff_names):
    """칸 내용을 저장한다. staff_names = {직원 id: 이름} (담당자로 고를 수 있는 사람)."""
    meeting.topics.all().delete()
    MeetingTopic.objects.bulk_create([
        MeetingTopic(meeting=meeting, order=i, title=row['title'], notes=row['notes']) for i, row in enumerate(rows['topics'])])
    meeting.decisions.all().delete()
    MeetingDecision.objects.bulk_create([
        MeetingDecision(meeting=meeting, order=i, text=text) for i, text in enumerate(rows['decisions'])])

    meeting.guests.all().delete()
    MeetingGuest.objects.bulk_create([MeetingGuest(meeting=meeting, order=i, **guest) for i, guest in enumerate(rows['guests'])])

    existing = {task.pk: task for task in meeting.tasks.all()}
    now = timezone.now()
    for i, row in enumerate(rows['tasks']):
        task = existing.pop(row['id'], None) or MeetingTask(meeting=meeting)
        was_done = bool(task.pk and task.done)
        task.order, task.text = i, row['text']
        if row['assignee_id'] in staff_names:
            task.assignee_id, task.assignee_name = row['assignee_id'], staff_names[row['assignee_id']]
        else:
            task.assignee_id, task.assignee_name = None, row['assignee_name']
        task.due_date = datetime.strptime(row['due'], '%Y-%m-%d').date() if row['due'] else None
        task.done = row['done']
        if task.done and not was_done:
            task.done_at, task.done_by = now, user
        elif not task.done:
            task.done_at, task.done_by = None, None
        task.save()
    for task in existing.values():
        task.delete()


def form_rows(meeting):
    """작성 화면에 깔아 줄 칸 내용. 칸이 생기기 전에 적은 안건 글은 한 줄씩 안건으로 옮겨 보여 준다."""
    if not meeting:
        return {'topics': [], 'decisions': [], 'tasks': [], 'guests': []}
    guests = [{'company': g.company, 'name': g.name, 'title': g.title} for g in meeting.guests.all()] if meeting.pk else []
    if not guests and (meeting.other_attendees or '').strip():      # 명단 칸이 생기기 전에 글로 적은 것은 이름 칸으로 옮겨 보여 준다
        guests = [{'company': '', 'name': piece.strip()[:40], 'title': ''} for piece in meeting.other_attendees.split(',') if piece.strip()]
    topics = [{'title': t.title, 'notes': t.notes} for t in meeting.topics.all()] if meeting.pk else []
    if not topics and (meeting.agenda or '').strip():
        topics = [{'title': line.strip()[:200], 'notes': ''} for line in meeting.agenda.splitlines() if line.strip()]
    return {
        'topics': topics, 'guests': guests,
        'decisions': [d.text for d in meeting.decisions.all()] if meeting.pk else [],
        'tasks': [{'id': t.pk, 'text': t.text, 'assignee_id': t.assignee_id, 'assignee_name': t.assignee_name,
                   'due': t.due_date.isoformat() if t.due_date else '', 'done': t.done} for t in meeting.tasks.all()] if meeting.pk else [],
    }


def can_toggle(user, task):
    """완료 표시는 담당자, 회의 작성자, 관리자가 한다."""
    if not user.is_authenticated:
        return False
    return user.is_superuser or task.assignee_id == user.pk or task.meeting.author_id == user.pk


def view_rows(meeting, user):
    """보기·인쇄 화면용."""
    today = timezone.localdate()
    tasks = list(meeting.tasks.select_related('meeting'))
    for task in tasks:
        task.overdue = bool(not task.done and task.due_date and task.due_date < today)
        task.can_toggle = can_toggle(user, task)
    return {'topics': list(meeting.topics.all()), 'decisions': list(meeting.decisions.all()), 'tasks': tasks,
            'tasks_done': sum(1 for task in tasks if task.done), 'guests': [guest_label(guest) for guest in meeting.guests.all()]}


@require_POST
def _task_toggle(request, pk):
    task = get_object_or_404(MeetingTask.objects.select_related('meeting'), pk=pk)
    if not can_toggle(request.user, task):
        messages.error(request, '담당자나 회의 작성자만 완료 표시를 바꿀 수 있습니다.')
    else:
        task.done = not task.done
        task.done_at, task.done_by = (timezone.now(), request.user) if task.done else (None, None)
        task.save(update_fields=['done', 'done_at', 'done_by'])
    back = request.POST.get('next', '')
    if back and url_has_allowed_host_and_scheme(back, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
        return redirect(back)
    return redirect(reverse('material:meeting_detail', args=[task.meeting_id]) + '#tasks')


def _my_tasks(request):
    show = request.GET.get('show', 'open')
    if show not in ('open', 'done', 'all'):
        show = 'open'
    mine = MeetingTask.objects.filter(assignee=request.user).select_related('meeting')
    counts = {'open': mine.filter(done=False).count(), 'done': mine.filter(done=True).count()}
    rows = mine if show == 'all' else mine.filter(done=(show == 'done'))
    today = timezone.localdate()
    tasks = sorted(rows, key=lambda t: (t.done, t.due_date is None, t.due_date or today, -t.pk))[:300]
    for task in tasks:
        task.overdue = bool(not task.done and task.due_date and task.due_date < today)
        task.due_today = bool(not task.done and task.due_date == today)
    return render(request, 'material/meeting_tasks.html', {
        'tasks': tasks, 'show': show, 'counts': counts, 'overdue_count': sum(1 for t in tasks if t.overdue)})


def meeting_task_toggle(request, pk):
    from .meetings import internal_required          # meetings가 이 모듈을 쓰므로 여기서 불러온다
    return internal_required(_task_toggle)(request, pk)


def meeting_my_tasks(request):
    from .meetings import internal_required
    return internal_required(_my_tasks)(request)
