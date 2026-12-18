"""[업무포털] 회의 비회원 보기: 소집 메일의 링크를 가진 사람은 로그인 없이 그 회의 하나만 본다.

- 링크에 든 긴 열쇠(guest_key)가 곧 출입증이다. 회의 번호만으로는 열리지 않는다.
- 비회원은 보기·인쇄와 회의록 쓰기만 한다(이름을 적고 쓴다. 안건 칸·손익·의견은 못 적는다). 다른 회의나 메뉴로 가는 길은 화면에 없고,
  주소를 쳐도 로그인 화면으로 간다.
- 링크는 기한 없이 열려 있어 나중에도 회의록을 볼 수 있다. 작성자가 [다시 만들기]를 누르면 예전 링크는 바로 못 쓰게 된다.
- 로그인한 내부 직원이라도 참석자가 아니면 이 링크로 비회원처럼 본다.
"""
import mimetypes
import secrets

from django.contrib import messages
from django.http import FileResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST

from . import meeting_files, meeting_live
from .models import Meeting, MeetingFile, MeetingImage

IMAGE_PATH = '/wms/portal/meetings/image/'


def ensure_key(meeting):
    if not meeting.guest_key:
        meeting.guest_key = secrets.token_urlsafe(32)
        Meeting.objects.filter(pk=meeting.pk).update(guest_key=meeting.guest_key)
    return meeting.guest_key


def gate_url(request, meeting):
    return request.build_absolute_uri(reverse('material:meeting_guest', args=[meeting.guest_key]))


def _find(key):
    meeting = Meeting.objects.select_related('author', 'author__profile').filter(guest_key=key).first() if key else None
    return meeting


def _sealed(response):
    """열쇠가 든 주소가 다른 사이트나 검색에 새지 않게 한다."""
    response['Referrer-Policy'] = 'same-origin'      # 바깥 사이트로는 주소를 넘기지 않는다 (no-referrer로 하면 의견 남기기가 위조 요청 검사에 걸린다)
    response['X-Robots-Tag'] = 'noindex, nofollow'
    response['Cache-Control'] = 'no-store'
    return response


def _closed(request):
    return _sealed(render(request, 'material/meeting_guest_closed.html', status=404))


def _context(request, meeting):
    from .meetings import _detail_context, attendee_text, print_options
    context = _detail_context(request, meeting)
    key = meeting.guest_key
    context.update({
        'guest_key': key, 'can_manage': False, 'attendee_text': attendee_text(meeting),
        'files': meeting_files.file_rows(meeting, guest_key=key),
        'body_html': _shown(key)(meeting.body), 'body_rev': meeting.body_rev,
        'can_write': meeting.status == 'PLANNED',                # 비회원도 회의록은 쓴다. 확정하면 못 쓴다
        **print_options(request),
    })
    return context


def _shown(key):
    """회의록의 그림 주소를 비회원용 주소로 바꾼다 (원래 주소는 내부 직원만 열 수 있다)."""
    return lambda html: html.replace(f'src="{IMAGE_PATH}', f'src="{reverse("material:meeting_guest", args=[key])}image/')


def _guest_key(request):
    """비회원 한 사람(한 접속)을 가리는 표. 회의록 쓸 차례를 잡을 때 쓴다."""
    if not request.session.get('meeting_guest_id'):
        request.session['meeting_guest_id'] = secrets.token_hex(12)
    return 'g' + request.session['meeting_guest_id']


def meeting_guest(request, key):
    """메일 링크로 들어온 첫 화면: 로그인하거나, 비회원으로 본다."""
    from .meetings import can_view, is_internal
    meeting = _find(key)
    if not meeting:
        return _closed(request)
    if can_view(request.user, meeting):
        return redirect('material:meeting_detail', pk=meeting.pk)
    if is_internal(request.user):                               # 참석자가 아닌 직원은 비회원처럼 본다
        return redirect('material:meeting_guest_view', key=key)
    # 로그인하면 이 주소로 돌아와, 참석자는 보통 화면으로 가고 아니면 비회원 보기로 간다
    return _sealed(render(request, 'material/meeting_guest_gate.html', {
        'meeting': meeting, 'guest_key': key, 'detail_url': reverse('material:meeting_guest', args=[key]),
        'failed': request.GET.get('failed') == '1'}))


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
    return _sealed(render(request, 'material/meeting_print.html', _context(request, meeting)))


def meeting_guest_live(request, key):
    meeting = _find(key)
    if not meeting:
        return JsonResponse({}, status=404)
    rev = request.GET.get('rev', '')
    return _sealed(JsonResponse(meeting_live.state(meeting, _guest_key(request), int(rev) if rev.isdigit() else None, _shown(key))))


@require_POST
def meeting_guest_live_save(request, key):
    """비회원은 회의록만 쓴다: 쓰기(body)와 작성 완료(body_release)."""
    meeting = _find(key)
    if not meeting:
        return JsonResponse({}, status=404)
    me, what, done = _guest_key(request), request.POST.get('what', ''), False
    name = request.POST.get('name', '').strip()[:40]
    if meeting.status != 'PLANNED':
        return _sealed(JsonResponse({'ok': False, **meeting_live.state(meeting, me, None, _shown(key))}, status=403))
    if what == 'body' and name:
        request.session['meeting_guest_name'] = name
        # 화면에 보인 비회원용 그림 주소를 원래 주소로 되돌려 저장한다
        html = request.POST.get('html', '').replace(f'src="{reverse("material:meeting_guest", args=[key])}image/', f'src="{IMAGE_PATH}')
        done = meeting_live.save_body(meeting, me, f'{name} (비회원)', html)
    elif what == 'body_release':
        done = meeting_live.release_body(meeting, me)
    meeting = Meeting.objects.get(pk=meeting.pk)
    rev = request.POST.get('rev', '')
    have = meeting.body_rev if what == 'body' and done else int(rev) if rev.isdigit() else None
    return _sealed(JsonResponse({'ok': bool(done), **meeting_live.state(meeting, me, have, _shown(key))}))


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
        messages.error(request, '소집자만 비회원 링크를 바꿀 수 있습니다.')
    else:
        had = bool(meeting.guest_key)
        Meeting.objects.filter(pk=pk).update(guest_key=secrets.token_urlsafe(32))
        messages.success(request, '비회원 링크를 새로 만들었습니다. 예전 링크는 더 이상 열리지 않습니다.' if had else '비회원 링크를 만들었습니다.')
    return redirect('material:meeting_detail', pk=pk)


def meeting_guest_reset(request, pk):
    from .meetings import internal_required
    return internal_required(_guest_reset)(request, pk)
