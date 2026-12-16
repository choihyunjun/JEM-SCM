"""[업무포털] 회의 비회원 보기: 소집 메일의 링크를 가진 사람은 로그인 없이 그 회의 하나만 본다.

- 링크에 든 긴 열쇠(guest_key)가 곧 출입증이다. 회의 번호만으로는 열리지 않는다.
- 비회원은 보기·의견 남기기·인쇄만 한다. 다른 회의나 메뉴로 가는 길은 화면에 없고, 주소를 쳐도 로그인 화면으로 간다.
- 열쇠는 회의일(없으면 소집 메일 발송일, 그것도 없으면 작성일)에서 VALID_DAYS일이 지나면 닫힌다.
  작성자가 [다시 만들기]를 누르면 예전 링크는 바로 못 쓰게 된다.
"""
import mimetypes
import secrets
from datetime import timedelta

from django.contrib import messages
from django.http import FileResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from . import meeting_files
from .models import Meeting, MeetingComment, MeetingFile, MeetingImage

VALID_DAYS = 14
COMMENTS_PER_HOUR = 20             # 한 회의에 비회원 의견이 한 시간에 이보다 많이 달리면 잠시 받지 않는다
IMAGE_PATH = '/wms/portal/meetings/image/'


def ensure_key(meeting):
    if not meeting.guest_key:
        meeting.guest_key = secrets.token_urlsafe(32)
        Meeting.objects.filter(pk=meeting.pk).update(guest_key=meeting.guest_key)
    return meeting.guest_key


def expires_at(meeting):
    return (meeting.meeting_at or meeting.invited_at or meeting.created_at) + timedelta(days=VALID_DAYS)


def link_open(meeting):
    return bool(meeting.guest_key) and timezone.now() <= expires_at(meeting)


def gate_url(request, meeting):
    return request.build_absolute_uri(reverse('material:meeting_guest', args=[meeting.guest_key]))


def _find(key):
    meeting = Meeting.objects.select_related('author', 'author__profile').filter(guest_key=key).first() if key else None
    return meeting if meeting and link_open(meeting) else None


def _sealed(response):
    """열쇠가 든 주소가 다른 사이트나 검색에 새지 않게 한다."""
    response['Referrer-Policy'] = 'same-origin'      # 바깥 사이트로는 주소를 넘기지 않는다 (no-referrer로 하면 의견 남기기가 위조 요청 검사에 걸린다)
    response['X-Robots-Tag'] = 'noindex, nofollow'
    response['Cache-Control'] = 'no-store'
    return response


def _closed(request):
    return _sealed(render(request, 'material/meeting_guest_closed.html', status=404))


def _context(request, meeting):
    from .meetings import _detail_context, attendee_text
    context = _detail_context(request, meeting)
    key = meeting.guest_key
    context.update({
        'guest_key': key, 'can_manage': False, 'attendee_text': attendee_text(meeting),
        'files': meeting_files.file_rows(meeting, guest_key=key),
        # 그림 주소를 비회원용 주소로 바꾼다 (원래 주소는 내부 직원만 열 수 있다)
        'body_html': meeting.body.replace(f'src="{IMAGE_PATH}', f'src="{reverse("material:meeting_guest", args=[key])}image/'),
    })
    return context


def meeting_guest(request, key):
    """메일 링크로 들어온 첫 화면: 로그인하거나, 비회원으로 본다."""
    from .meetings import is_internal
    meeting = _find(key)
    if not meeting:
        return _closed(request)
    detail = reverse('material:meeting_detail', args=[meeting.pk])
    if is_internal(request.user):
        return redirect(detail)
    return _sealed(render(request, 'material/meeting_guest_gate.html', {
        'meeting': meeting, 'guest_key': key, 'detail_url': detail, 'failed': request.GET.get('failed') == '1'}))


def meeting_guest_view(request, key):
    meeting = _find(key)
    if not meeting:
        return _closed(request)
    context = _context(request, meeting)
    context['guest_name'] = request.session.get('meeting_guest_name', '')
    return _sealed(render(request, 'material/meeting_guest_view.html', context))


def meeting_guest_print(request, key):
    meeting = _find(key)
    if not meeting:
        return _closed(request)
    context = _context(request, meeting)
    context['with_comments'] = request.GET.get('comments') == '1'
    return _sealed(render(request, 'material/meeting_print.html', context))


@require_POST
def meeting_guest_comment(request, key):
    meeting = _find(key)
    if not meeting:
        return _closed(request)
    name, text = request.POST.get('name', '').strip()[:40], request.POST.get('text', '').strip()
    back = reverse('material:meeting_guest_view', args=[key]) + '#comments'
    recent = MeetingComment.objects.filter(meeting=meeting, author__isnull=True, created_at__gte=timezone.now() - timedelta(hours=1)).count()
    if not name or not text:
        messages.error(request, '이름과 의견을 모두 적어 주세요.')
    elif recent >= COMMENTS_PER_HOUR:
        messages.error(request, '의견이 너무 많이 들어왔습니다. 잠시 뒤에 다시 남겨 주세요.')
    else:
        MeetingComment.objects.create(meeting=meeting, author=None, guest_name=name, text=text[:4000])
        request.session['meeting_guest_name'] = name            # 다음 의견 때 이름을 다시 적지 않게
    return redirect(back)


def meeting_guest_image(request, key, pk):
    meeting = _find(key)
    if not meeting:
        return _closed(request)
    image = get_object_or_404(MeetingImage, pk=pk, meeting=meeting)   # 그 회의에 넣은 그림만
    kind = mimetypes.guess_type(image.file.name)[0] or 'application/octet-stream'
    response = FileResponse(image.file.open('rb'), content_type=kind)
    response['X-Content-Type-Options'] = 'nosniff'
    response['Cache-Control'] = 'private, max-age=3600'
    response['Referrer-Policy'] = 'same-origin'
    return response


def meeting_guest_file(request, key, pk):
    meeting = _find(key)
    if not meeting:
        return _closed(request)
    return meeting_files.send(get_object_or_404(MeetingFile, pk=pk, meeting=meeting))   # 그 회의의 첨부만


@require_POST
def _guest_reset(request, pk):
    from .meetings import can_manage
    meeting = get_object_or_404(Meeting, pk=pk)
    if not can_manage(request.user, meeting):
        messages.error(request, '작성자만 비회원 링크를 바꿀 수 있습니다.')
    else:
        had = bool(meeting.guest_key)
        Meeting.objects.filter(pk=pk).update(guest_key=secrets.token_urlsafe(32))
        messages.success(request, '비회원 링크를 새로 만들었습니다. 예전 링크는 더 이상 열리지 않습니다.' if had else '비회원 링크를 만들었습니다.')
    return redirect('material:meeting_detail', pk=pk)


def meeting_guest_reset(request, pk):
    from .meetings import internal_required
    return internal_required(_guest_reset)(request, pk)
