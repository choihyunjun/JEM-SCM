"""[업무포털] 회의: 소집(주제·안건 배포, 메일) → 사전 의견 → 회의록 작성 → 인쇄(PDF).

회의는 지정한 참석자(작성자·관리자 포함)만 보고 의견을 단다. 고치기·지우기·소집 메일은 작성자와 관리자만 한다.
참석자가 아닌 사람은 비회원 링크(material/meeting_guest.py)를 받아야 그 회의 하나를 본다.
안건별 추진 현황·손익 참고자료·다음 회의 소집은 material/meeting_format.py에 있다.
회의 내용은 화면의 작성 도구가 만든 HTML이라, 저장할 때 clean_html()로 허용한 서식만 남긴다.
"""
import logging
import mimetypes
import re
from datetime import datetime
from functools import wraps
from html import escape
from html.parser import HTMLParser

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User
from django.core.mail import send_mail
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, Q
from django.http import FileResponse, HttpResponseForbidden, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from . import meeting_files, meeting_format, meeting_guest, meeting_items
from .models import Meeting, MeetingComment, MeetingImage, MeetingTopic

logger = logging.getLogger(__name__)

IMAGE_MAX_BYTES = 5 * 1024 * 1024
IMAGE_KINDS = {'png': b'\x89PNG', 'jpg': b'\xff\xd8', 'jpeg': b'\xff\xd8', 'gif': b'GIF8', 'webp': b'RIFF'}
IMAGE_SRC = re.compile(r'^/wms/portal/meetings/image/(\d+)/$')

# ── 회의 내용에 남길 수 있는 서식 ──
ALLOWED_TAGS = {'p', 'div', 'br', 'span', 'b', 'strong', 'i', 'em', 'u', 's', 'strike', 'h1', 'h2', 'h3', 'ul', 'ol', 'li',
                'blockquote', 'a', 'table', 'thead', 'tbody', 'tr', 'td', 'th', 'img', 'hr'}
VOID_TAGS = {'br', 'img', 'hr'}
DROP_WITH_CONTENT = {'script', 'style', 'iframe', 'object', 'embed', 'form', 'svg', 'math', 'template', 'noscript',
                     'textarea', 'select', 'button', 'title', 'head'}
ALLOWED_STYLES = {'color', 'background-color', 'font-size', 'font-family', 'font-weight', 'font-style', 'text-decoration',
                  'text-decoration-line', 'text-align', 'line-height', 'margin-left', 'width'}
ALLOWED_CLASSES = {'mt-check', 'is-done', 'mt-page-break', 'mt-todo'}
STYLE_VALUE = re.compile(r'^[#\w\s.,%()\-\'"가-힣]{1,120}$')


def _clean_style(value):
    kept = []
    for part in (value or '').split(';'):
        name, _, text = part.partition(':')
        name, text = name.strip().lower(), text.strip()
        if name in ALLOWED_STYLES and STYLE_VALUE.match(text) and 'url' not in text.lower() and 'expression' not in text.lower():
            kept.append(f'{name}: {text}')
    return '; '.join(kept)


class _Cleaner(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out, self.open, self.skip = [], [], 0

    def handle_starttag(self, tag, attrs):
        if tag in DROP_WITH_CONTENT:
            self.skip += 1
            return
        if self.skip or tag not in ALLOWED_TAGS:
            return
        given, kept = dict(attrs), []
        style = _clean_style(given.get('style'))
        if style:
            kept.append(('style', style))
        classes = [c for c in (given.get('class') or '').split() if c in ALLOWED_CLASSES]
        if classes:
            kept.append(('class', ' '.join(classes)))
        if tag == 'a':
            href = (given.get('href') or '').strip()
            if not re.match(r'^(https?://|mailto:)', href, re.I):
                return                                         # 주소가 안전하지 않은 링크는 글자만 남긴다
            kept += [('href', href), ('target', '_blank'), ('rel', 'noopener noreferrer')]
        elif tag == 'img':
            src = (given.get('src') or '').strip()
            if not IMAGE_SRC.match(src):
                return                                         # 이 시스템에 올린 그림만
            kept += [('src', src), ('alt', (given.get('alt') or '')[:100])]
        elif tag in ('td', 'th'):
            for name in ('colspan', 'rowspan'):
                if (given.get(name) or '').isdigit() and 1 < int(given[name]) <= 50:
                    kept.append((name, given[name]))
        self.out.append('<%s%s>' % (tag, ''.join(f' {k}="{escape(v, quote=True)}"' for k, v in kept)))
        if tag not in VOID_TAGS:
            self.open.append(tag)

    def handle_endtag(self, tag):
        if tag in DROP_WITH_CONTENT:
            self.skip = max(0, self.skip - 1)
            return
        if self.skip or tag in VOID_TAGS or tag not in self.open:
            return
        while self.open:
            closing = self.open.pop()
            self.out.append(f'</{closing}>')
            if closing == tag:
                break

    def handle_data(self, data):
        if not self.skip:
            self.out.append(escape(data, quote=False))


def clean_html(text):
    """허용한 태그·서식만 남긴다. 스크립트·이벤트 속성·바깥 그림은 모두 빠진다."""
    cleaner = _Cleaner()
    cleaner.feed(text or '')
    cleaner.close()
    while cleaner.open:
        cleaner.out.append(f'</{cleaner.open.pop()}>')
    return ''.join(cleaner.out).strip()


def body_image_ids(body):
    return {int(n) for n in re.findall(r'src="/wms/portal/meetings/image/(\d+)/"', body or '')}


# ── 사람 ──
def is_internal(user):
    profile = getattr(user, 'profile', None)
    return bool(user.is_authenticated and (user.is_superuser or (profile and profile.account_type == 'INTERNAL')))


def internal_required(view):
    @login_required
    @wraps(view)
    def inner(request, *args, **kwargs):
        if not is_internal(request.user):
            return HttpResponseForbidden('내부 직원만 볼 수 있습니다.')
        return view(request, *args, **kwargs)
    return inner


def person_name(user):
    if not user:
        return '-'
    profile = getattr(user, 'profile', None)
    return (getattr(profile, 'display_name', '') or '').strip() or user.get_full_name().strip() or user.username


def person_label(user):
    profile = getattr(user, 'profile', None)
    extra = ' '.join(x for x in ((getattr(profile, 'department', '') or '').strip(),
                                 (getattr(profile, 'position', '') or '').strip()) if x)
    return f'{person_name(user)} ({extra})' if extra else person_name(user)


def staff_choices():
    """참석자로 고를 수 있는 내부 직원. (id, 이름, 부서·직급, 메일 있음)"""
    people = (User.objects.filter(is_active=True)
              .filter(Q(profile__account_type='INTERNAL') | Q(is_superuser=True)).select_related('profile').distinct())
    rows = [{'id': u.pk, 'name': person_name(u), 'label': person_label(u), 'has_email': bool(u.email),
             'detail': person_label(u)[len(person_name(u)):].strip(' ()')} for u in people]
    return sorted(rows, key=lambda r: r['label'])


def department_choices(current=''):
    """소집부서로 고를 수 있는 부서: 가입 신청 목록 + 지금 직원 계정에 들어 있는 부서 (+ 이미 적혀 있는 값)."""
    from orders.signup import DEPARTMENTS
    used = (User.objects.filter(is_active=True).filter(Q(profile__account_type='INTERNAL') | Q(is_superuser=True))
            .values_list('profile__department', flat=True))
    names = list(DEPARTMENTS)
    for name in sorted({(value or '').strip() for value in used} - {''}) + [(current or '').strip()]:
        if name and name not in names:
            names.append(name)
    return names


def parse_emails(text):
    """쉼표·세미콜론·빈칸·줄바꿈으로 나뉜 메일 주소. Returns (주소 목록, 잘못된 것 목록). 같은 주소는 한 번만."""
    from django.core.exceptions import ValidationError
    from django.core.validators import validate_email
    good, bad, seen = [], [], set()
    for word in re.split(r'[,;\s]+', text or ''):
        word = word.strip().strip('<>')
        if not word or word.lower() in seen:
            continue
        seen.add(word.lower())
        try:
            validate_email(word)
            good.append(word)
        except ValidationError:
            bad.append(word)
    return good, bad


def can_manage(user, meeting):
    return user.is_superuser or meeting.author_id == user.pk


def can_change(user, meeting):
    """개요·안건 고치기, 지우기: 소집 상태에서는 소집자·관리자, 회의록을 확정한 뒤에는 확정을 풀어야 하고, 종결하면 관리자만 지울 수 있다."""
    return can_manage(user, meeting) and meeting.status == 'PLANNED'


def can_delete(user, meeting):
    return can_manage(user, meeting) and (meeting.status != 'CLOSED' or user.is_superuser)


def can_view(user, meeting):
    """회의는 작성자·참석자·관리자만 본다."""
    if not is_internal(user):
        return False
    return user.is_superuser or meeting.author_id == user.pk or meeting.attendees.filter(pk=user.pk).exists()


def visible_meetings(user):
    rows = Meeting.objects.all()
    return rows if user.is_superuser else rows.filter(Q(author=user) | Q(attendees=user)).distinct()


def for_viewers(view):
    """회의 번호(pk)를 받아 볼 수 있는 사람에게만 연다. view(request, meeting)"""
    @internal_required
    @wraps(view)
    def inner(request, pk, *args, **kwargs):
        meeting = get_object_or_404(Meeting.objects.select_related('author', 'author__profile'), pk=pk)
        if not can_view(request.user, meeting):
            messages.error(request, '참석자만 볼 수 있는 회의입니다.')
            return redirect('material:meeting_list')
        return view(request, meeting, *args, **kwargs)
    return inner


def attendee_text(meeting):
    names = [person_label(u) for u in meeting.attendees.select_related('profile')]
    if meeting.other_attendees.strip():
        names.append(meeting.other_attendees.strip())
    return ', '.join(names)


# ── 화면 ──
@internal_required
def meeting_list(request):
    word = request.GET.get('q', '').strip()
    scope = request.GET.get('scope', '')
    rows = Meeting.objects.filter(pk__in=visible_meetings(request.user).values('pk')).select_related('author', 'author__profile').annotate(
        comment_count=Count('comments', distinct=True), attendee_count=Count('attendees', distinct=True),
        topic_count=Count('topics', distinct=True), topic_done=Count('topics', filter=Q(topics__status='DONE'), distinct=True))
    if word:
        rows = rows.filter(
            Q(title__icontains=word) | Q(agenda__icontains=word) | Q(body__icontains=word)
            | Q(pk__in=MeetingTopic.objects.filter(Q(plan__icontains=word) | Q(progress__icontains=word) | Q(steps__text__icontains=word))
                .values('meeting_id')))
    if scope == 'mine':
        rows = rows.filter(Q(author=request.user) | Q(attendees=request.user)).distinct()
    page = Paginator(rows.order_by('-meeting_at', '-id'), 20).get_page(request.GET.get('page'))
    now = timezone.now()
    attending = set(Meeting.attendees.through.objects.filter(user=request.user, meeting__in=[m.pk for m in page])
                    .values_list('meeting_id', flat=True))
    for meeting in page:
        meeting.author_name = person_name(meeting.author)
        meeting.mine = meeting.author_id == request.user.pk or meeting.pk in attending
        meeting.is_past = bool(meeting.meeting_at and meeting.meeting_at < now)
        meeting.when_group = '일시 미정' if not meeting.meeting_at else '지난 회의' if meeting.is_past else '예정된 회의'
    return render(request, 'material/meeting_list.html', {'page_obj': page, 'q': word, 'scope': scope,
                                                          'sees_all': request.user.is_superuser})


@internal_required
def meeting_edit(request, pk=None):
    meeting = get_object_or_404(Meeting, pk=pk) if pk else None
    if meeting and not can_manage(request.user, meeting):
        messages.error(request, '소집자만 고칠 수 있습니다.')
        return redirect('material:meeting_detail', pk=meeting.pk)
    if meeting and not can_change(request.user, meeting):
        messages.error(request, '회의록을 확정한 회의는 고칠 수 없습니다. 확정을 풀고 고쳐 주세요.')
        return redirect('material:meeting_detail', pk=meeting.pk)
    if request.method == 'POST':
        title = request.POST.get('title', '').strip()
        when_text = request.POST.get('meeting_at', '').strip()
        when, error = None, ''
        if when_text:
            try:
                when = timezone.make_aware(datetime.strptime(when_text, '%Y-%m-%dT%H:%M'))
            except ValueError:
                error = '회의 일시를 확인해 주세요.'
        if not title:
            error = '회의 제목을 입력해 주세요.'
        emails, wrong = parse_emails(request.POST.get('extra_emails', ''))
        if wrong:
            error = '메일 주소를 확인해 주세요: ' + ', '.join(wrong)
        chosen = [int(v) for v in request.POST.getlist('attendees') if v.isdigit()]
        allowed = {row['id'] for row in staff_choices()}
        body = clean_html(request.POST.get('body', ''))
        # 칸(안건·다음 회의 보고 안건·외부 참석자)은 한 덩어리로 온다. 안건 글은 안건 제목을 모아 만든다
        rows = meeting_items.posted_rows(request.POST.get('rows')) if 'rows' in request.POST else None
        values = {
            'title': title[:120], 'meeting_at': when, 'place': request.POST.get('place', '').strip()[:80],
            'agenda': meeting_items.agenda_text(rows) if rows is not None else request.POST.get('agenda', '').strip(),
            'other_attendees': (meeting_items.guest_text(rows) if rows is not None
                                else request.POST.get('other_attendees', '').strip()[:200]),
            'extra_emails': ', '.join(emails) if not wrong else request.POST.get('extra_emails', '').strip(),
            'kind': 'PNL' if request.POST.get('kind') == 'PNL' else '',
            'section': request.POST.get('kind', '')[2:].strip()[:60] if request.POST.get('kind', '').startswith('G:') else '',   # 양식 목록의 부문별 회의
            'site': request.POST.get('site', '').strip()[:40], 'organizer': request.POST.get('organizer', '').strip()[:60],
            'pnl_period': meeting_format.clean_period(request.POST.get('pnl_period')),
        }
        # 회의록·상태·손익은 보기 화면에서 고친다(material/meeting_live.py). 작성 화면이 보내지 않으면 건드리지 않는다
        if 'body' in request.POST:
            values['body'] = body
        if 'pnl' in request.POST:
            values['pnl'] = meeting_format.posted_pnl(request.POST.get('pnl'))
        if error:
            messages.error(request, error)
            draft = meeting or Meeting()
            for name, value in values.items():
                setattr(draft, name, value)
            return render(request, 'material/meeting_edit.html', {
                'meeting': draft, 'is_new': meeting is None, 'staff': staff_choices(), 'chosen': chosen,
                'rows': rows if rows is not None else meeting_items.form_rows(draft),
                'required_topics': meeting_items.required_topic_items(),
                'files': meeting_files.file_rows(meeting) if meeting else [], 'file_limits': FILE_LIMITS,
                'pnl': meeting_format.pnl_view(draft), 'pnl_items': meeting_format.PNL_ITEMS,
                'departments': department_choices(draft.organizer),
                'meeting_at_value': when_text, 'author_id': (meeting.author_id if meeting else None) or request.user.pk})
        with transaction.atomic():
            if meeting is None:
                meeting = Meeting(author=request.user)
            for name, value in values.items():
                setattr(meeting, name, value)
            meeting.save()
            # 작성자는 고르지 않아도 늘 참석자다
            meeting.attendees.set({pk_ for pk_ in chosen if pk_ in allowed} | ({meeting.author_id} if meeting.author_id else set()))
            MeetingImage.objects.filter(pk__in=body_image_ids(body), meeting__isnull=True,
                                        uploaded_by=request.user).update(meeting=meeting)
            if rows is not None:
                meeting_items.save_rows(meeting, rows)
        # 첨부: 지우겠다고 표시한 것을 지우고, 새로 고른 파일을 붙인다
        for item in meeting.files.filter(pk__in=[int(v) for v in request.POST.getlist('remove_files') if v.isdigit()]):
            meeting_files.remove_file(item)
        added, file_errors = meeting_files.add_files(meeting, request.FILES.getlist('files'), request.user)
        for file_error in file_errors:
            messages.error(request, file_error)
        messages.success(request, '저장했습니다.')
        return redirect('material:meeting_detail', pk=meeting.pk)
    chosen = list(meeting.attendees.values_list('pk', flat=True)) if meeting else []
    when_value = timezone.localtime(meeting.meeting_at).strftime('%Y-%m-%dT%H:%M') if meeting and meeting.meeting_at else ''
    return render(request, 'material/meeting_edit.html', {
        'meeting': meeting or Meeting(), 'is_new': meeting is None, 'staff': staff_choices(), 'chosen': chosen,
        'rows': meeting_items.form_rows(meeting),
        'required_topics': meeting_items.required_topic_items(),
        'files': meeting_files.file_rows(meeting) if meeting else [], 'file_limits': FILE_LIMITS,
        'pnl': meeting_format.pnl_view(meeting or Meeting()), 'pnl_items': meeting_format.PNL_ITEMS,
        'departments': department_choices(meeting.organizer if meeting else ''),
        'meeting_at_value': when_value, 'author_id': (meeting.author_id if meeting else None) or request.user.pk})


FILE_LIMITS = {'file': meeting_files.FILE_MAX_BYTES, 'request': meeting_files.REQUEST_MAX_BYTES,
               'file_text': meeting_files.size_text(meeting_files.FILE_MAX_BYTES),
               'request_text': meeting_files.size_text(meeting_files.REQUEST_MAX_BYTES)}


def _can_delete_comment(user, comment, meeting):
    """본인 의견은 본인이, 비회원이 남긴 의견은 회의 작성자가 지운다. 관리자는 모두."""
    if not user.is_authenticated:
        return False
    return user.is_superuser or comment.author_id == user.pk or (comment.author_id is None and meeting.author_id == user.pk)


def _detail_context(request, meeting):
    comments = list(meeting.comments.select_related('author', 'author__profile'))
    for comment in comments:
        comment.author_name = f'{comment.guest_name} (비회원)' if comment.guest_name else person_name(comment.author)
        comment.can_delete = _can_delete_comment(request.user, comment, meeting)
    attendees = list(meeting.attendees.select_related('profile'))
    rows = meeting_items.view_rows(meeting)
    meeting_format.decorate_topics(rows['topics'])
    previous = meeting.previous if meeting.previous_id else None
    following = meeting.next_meetings.order_by('id').first()
    return {
        **rows,
        'guests': rows['guests'] or ([meeting.other_attendees.strip()] if meeting.other_attendees.strip() else []),
        'is_pnl': meeting.kind == 'PNL', 'pnl': meeting_format.pnl_view(meeting), 'period_text': meeting_format.period_text(meeting),
        'can_report': meeting_format.can_report(request.user, meeting), 'status_choices': MeetingTopic.STATUS_CHOICES,
        'required_topics': meeting_items.required_topic_items(),
        'body_rev': meeting.body_rev, 'followups_data': [{'title': f.title, 'dept': f.dept} for f in rows['followups']],
        'steps_data': {str(t.pk): [meeting_format.step_data(step) for step in t.step_rows] for t in rows['topics']},
        'checks_data': {str(t.pk): [{k: row[k] for k in ('text', 'due', 'owner', 'result', 'state')} for row in t.check_list]
                        for t in rows['topics'] if t.check_list},
        'check_states': meeting_format.CHECK_STATES,
        'previous': previous if previous and can_view(request.user, previous) else None,
        'following': following if following and can_view(request.user, following) else None,
        'meeting': meeting, 'comments': comments, 'can_manage': can_manage(request.user, meeting),
        'can_change': can_change(request.user, meeting), 'can_delete': can_delete(request.user, meeting),
        'can_unend': meeting.status == 'CLOSED' and request.user.is_superuser,
        'frozen': meeting.status == 'CLOSED' and not request.user.is_superuser,       # 종결한 회의는 첨부도 못 바꾼다
        'author_name': person_name(meeting.author), 'body_html': meeting.body,
        'files': meeting_files.file_rows(meeting, request.user), 'file_limits': FILE_LIMITS,
        'guest_link': meeting_guest.gate_url(request, meeting) if meeting.guest_key else '',
        'attendees': [{'label': person_label(u), 'has_email': bool(u.email)} for u in attendees],
        'no_email': [person_name(u) for u in attendees if not u.email],
        'mail_count': len({u.email.lower() for u in attendees if u.email} | {e.lower() for e in parse_emails(meeting.extra_emails)[0]}),
    }


@for_viewers
def meeting_detail(request, meeting):
    return render(request, 'material/meeting_detail.html', _detail_context(request, meeting))


@for_viewers
def meeting_print(request, meeting):
    context = _detail_context(request, meeting)
    context['attendee_text'] = attendee_text(meeting)
    context.update(print_options(request))
    return render(request, 'material/meeting_print.html', context)


def print_options(request):
    """인쇄 화면에서 고르는 것: 의견 넣기, 결재칸 넣기(기본은 둘 다 뺀다). 고른 것은 주소에 남는다."""
    on = {name: request.GET.get(name) == '1' for name in ('comments', 'sign')}

    def link(flip):
        kept = [name for name in on if on[name] != (name == flip)]
        return '?' + '&'.join(f'{name}=1' for name in kept)
    return {'with_comments': on['comments'], 'with_sign': on['sign'], 'comments_url': link('comments'), 'sign_url': link('sign')}


@internal_required
@require_POST
def meeting_delete(request, pk):
    meeting = get_object_or_404(Meeting, pk=pk)
    if not can_delete(request.user, meeting):
        messages.error(request, '종결한 회의는 관리자만 지울 수 있습니다.' if can_manage(request.user, meeting) else '소집자만 지울 수 있습니다.')
        return redirect('material:meeting_detail', pk=pk)
    for image in meeting.images.all():
        image.file.delete(save=False)
    meeting_files.remove_all(meeting)
    meeting.delete()
    messages.success(request, '회의를 지웠습니다.')
    return redirect('material:meeting_list')


@require_POST
@for_viewers
def meeting_comment(request, meeting):
    pk = meeting.pk
    text = request.POST.get('text', '').strip()
    if not text:
        messages.error(request, '의견 내용을 입력해 주세요.')
    else:
        MeetingComment.objects.create(meeting=meeting, author=request.user, text=text[:4000])
    return redirect(reverse('material:meeting_detail', args=[pk]) + '#comments')


@internal_required
@require_POST
def meeting_comment_delete(request, pk):
    comment = get_object_or_404(MeetingComment.objects.select_related('meeting'), pk=pk)
    if not can_view(request.user, comment.meeting):
        messages.error(request, '참석자만 볼 수 있는 회의입니다.')
        return redirect('material:meeting_list')
    if _can_delete_comment(request.user, comment, comment.meeting):
        comment.delete()
    else:
        messages.error(request, '본인이 쓴 의견만 지울 수 있습니다.')
    return redirect(reverse('material:meeting_detail', args=[comment.meeting_id]) + '#comments')


# ── 소집 메일 ──
WEEKDAYS = '월화수목금토일'


def invite_body(meeting, link, sender):
    """소집 메일. 메일 프로그램마다 그리는 방식이 달라 표로만 짠다 (아웃룩은 둥근 모서리·div 여백을 무시하고, 어두운 화면에서는 색을 뒤집는다)."""
    if meeting.meeting_at:
        at = timezone.localtime(meeting.meeting_at)
        when = f'{at.month}월 {at.day}일 ({WEEKDAYS[at.weekday()]}) {at:%H:%M}'
    else:
        when = '일시 미정'
    topics = [topic.title for topic in meeting.topics.all()] if meeting.pk else []
    if not topics:
        topics = [line.strip() for line in (meeting.agenda or '').splitlines() if line.strip()]
    font = "font-family:'Malgun Gothic','맑은 고딕',sans-serif;"
    label = f'{font}font-size:12px;color:#6b7280;padding:7px 0;width:64px;vertical-align:top;'
    value = f'{font}font-size:14px;color:#111827;padding:7px 0;line-height:1.6;'
    info = ''.join(f'<tr><td style="{label}">{escape(k)}</td><td style="{value}">{escape(v)}</td></tr>' for k, v in (
        ('일시', when), ('장소', meeting.place or '미정'), ('소집자', sender), ('참석자', attendee_text(meeting) or '-')))
    if topics:
        agenda = ''.join(
            f'<tr><td style="{font}font-size:13px;font-weight:bold;color:#8b0000;padding:6px 0;width:26px;vertical-align:top;">{i}</td>'
            f'<td style="{font}font-size:14px;color:#111827;padding:6px 0;line-height:1.6;">{escape(title)}</td></tr>' for i, title in enumerate(topics, 1))
    else:
        agenda = f'<tr><td style="{font}font-size:13px;color:#6b7280;padding:6px 0;">안건이 아직 없습니다.</td></tr>'
    href = escape(link, quote=True)
    return f"""
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" bgcolor="#f3f4f6" style="background-color:#f3f4f6;">
<tr><td align="center" style="padding:28px 12px;">
  <table role="presentation" width="600" cellpadding="0" cellspacing="0" border="0" bgcolor="#ffffff" style="width:600px;max-width:100%;background-color:#ffffff;border:1px solid #e5e7eb;">
    <tr><td height="4" bgcolor="#8b0000" style="height:4px;line-height:4px;font-size:0;background-color:#8b0000;">&nbsp;</td></tr>
    <tr><td style="padding:28px 32px 6px;{font}font-size:12px;font-weight:bold;letter-spacing:1px;color:#8b0000;">회의 소집 안내</td></tr>
    <tr><td style="padding:0 32px 20px;{font}font-size:22px;font-weight:bold;line-height:1.4;color:#111827;">{escape(meeting.title)}</td></tr>
    <tr><td style="padding:0 32px;">
      <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="border-top:1px solid #e5e7eb;border-bottom:1px solid #e5e7eb;">
        <tr><td style="padding:10px 0;"><table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0">{info}</table></td></tr>
      </table>
    </td></tr>
    <tr><td style="padding:22px 32px 4px;{font}font-size:12px;font-weight:bold;color:#6b7280;">안건</td></tr>
    <tr><td style="padding:0 32px 8px;"><table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0">{agenda}</table></td></tr>
    <tr><td style="padding:18px 32px 8px;">
      <table role="presentation" cellpadding="0" cellspacing="0" border="0"><tr>
        <td bgcolor="#8b0000" style="background-color:#8b0000;padding:12px 26px;">
          <a href="{href}" style="{font}font-size:14px;font-weight:bold;color:#ffffff;text-decoration:none;">안건 확인하고 의견 남기기</a>
        </td>
      </tr></table>
    </td></tr>
    <tr><td style="padding:6px 32px 28px;{font}font-size:12px;line-height:1.7;color:#6b7280;">
      단추가 눌리지 않으면 이 주소를 여세요.<br><a href="{href}" style="color:#6b7280;">{escape(link)}</a>
    </td></tr>
  </table>
  <table role="presentation" width="600" cellpadding="0" cellspacing="0" border="0" style="width:600px;max-width:100%;">
    <tr><td align="center" style="padding:14px 0 0;{font}font-size:11px;color:#9ca3af;">진영전기(주) · JEM 업무 시스템에서 자동으로 보낸 메일입니다.</td></tr>
  </table>
</td></tr>
</table>"""


def send_invites(meeting, link, sender):
    """참석자 가운데 메일 주소가 있는 사람에게 소집 메일을 보낸다. Returns (보낸 이름들, 실패한 이름들, 주소 없는 이름들)"""
    from admin_app.models import NotificationLog
    when = timezone.localtime(meeting.meeting_at).strftime('%m/%d %H:%M') if meeting.meeting_at else '일시 미정'
    subject = f'[회의 소집] {meeting.title} ({when})'[:300]
    body = invite_body(meeting, link, sender)
    sent, failed, missing, targets, seen = [], [], [], [], set()
    for user in meeting.attendees.filter(is_active=True).select_related('profile'):
        if not user.email:
            missing.append(person_name(user))
        elif user.email.lower() not in seen:
            seen.add(user.email.lower())
            targets.append((user.email, person_name(user)))
    for address in parse_emails(meeting.extra_emails)[0]:          # 직접 적은 주소. 참석자와 겹치면 한 번만 보낸다
        if address.lower() not in seen:
            seen.add(address.lower())
            targets.append((address, address))
    for address, name in targets:
        log = NotificationLog.objects.create(event_type='MEETING_INVITE', recipient_email=address, recipient_name=name[:100],
                                             subject=subject, body=body, status='PENDING', reference_id=f'meeting:{meeting.pk}')
        try:
            send_mail(subject=subject, message='', html_message=body, from_email=settings.DEFAULT_FROM_EMAIL,
                      recipient_list=[address], fail_silently=False)
            log.status, log.sent_at = 'SENT', timezone.now()
            log.save(update_fields=['status', 'sent_at'])
            sent.append(name)
        except Exception as exc:
            logger.error('회의 소집 메일 실패 [%s]: %s', address, exc)
            log.status, log.error_message = 'FAILED', str(exc)
            log.save(update_fields=['status', 'error_message'])
            failed.append(name)
    return sent, failed, missing


@internal_required
@require_POST
def meeting_invite(request, pk):
    meeting = get_object_or_404(Meeting, pk=pk)
    if not can_manage(request.user, meeting):
        messages.error(request, '작성자만 소집 메일을 보낼 수 있습니다.')
        return redirect('material:meeting_detail', pk=pk)
    meeting_guest.ensure_key(meeting)                       # 메일의 링크는 계정이 없는 사람도 이 회의만 볼 수 있는 주소다
    link = meeting_guest.gate_url(request, meeting)
    sent, failed, missing = send_invites(meeting, link, person_name(request.user))
    if sent:
        Meeting.objects.filter(pk=pk).update(invited_at=timezone.now())
        messages.success(request, f'소집 메일을 {len(sent)}명에게 보냈습니다: {", ".join(sent)}')
    if failed:
        messages.error(request, f'메일 발송에 실패했습니다: {", ".join(failed)}')
    if missing:
        messages.warning(request, f'메일 주소가 없어 보내지 못했습니다: {", ".join(missing)}')
    if not (sent or failed or missing):
        messages.warning(request, '받는 사람이 없습니다. 회의를 고쳐 참석자나 메일 주소를 먼저 넣어 주세요.')
    return redirect('material:meeting_detail', pk=pk)


# ── 회의 내용에 넣는 그림 ──
@internal_required
@require_POST
def meeting_image_upload(request):
    upload = request.FILES.get('image')
    if not upload:
        return JsonResponse({'success': False, 'error': '그림 파일이 없습니다.'}, status=400)
    kind = upload.name.rsplit('.', 1)[-1].lower() if '.' in upload.name else ''
    if kind not in IMAGE_KINDS:
        return JsonResponse({'success': False, 'error': 'PNG·JPG·GIF·WEBP 그림만 넣을 수 있습니다.'}, status=400)
    if upload.size > IMAGE_MAX_BYTES:
        return JsonResponse({'success': False, 'error': '그림은 5MB까지 넣을 수 있습니다.'}, status=400)
    head = upload.read(12)
    upload.seek(0)
    if not head.startswith(IMAGE_KINDS[kind]):
        return JsonResponse({'success': False, 'error': '그림 파일이 아닙니다.'}, status=400)
    upload.name = f'{timezone.now():%Y%m%d%H%M%S}_{request.user.pk}.{kind}'      # 원래 파일 이름은 쓰지 않는다
    image = MeetingImage.objects.create(file=upload, uploaded_by=request.user)
    return JsonResponse({'success': True, 'url': reverse('material:meeting_image', args=[image.pk])})


@internal_required
def meeting_image(request, pk):
    image = get_object_or_404(MeetingImage.objects.select_related('meeting'), pk=pk)
    if not (can_view(request.user, image.meeting) if image.meeting_id else (image.uploaded_by_id == request.user.pk or request.user.is_superuser)):
        return HttpResponseForbidden('참석자만 볼 수 있습니다.')
    kind = mimetypes.guess_type(image.file.name)[0] or 'application/octet-stream'
    response = FileResponse(image.file.open('rb'), content_type=kind)
    response['X-Content-Type-Options'] = 'nosniff'
    response['Cache-Control'] = 'private, max-age=86400'
    return response
