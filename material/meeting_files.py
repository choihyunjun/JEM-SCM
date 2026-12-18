"""[업무포털] 회의 첨부 파일.

- 파일은 media 밖(PRIVATE_FILE_ROOT)에 임의의 이름으로 두고, 원래 이름은 DB에만 적는다.
- 내려받기는 화면 함수가 권한을 확인한 뒤 내보낸다: 내부 직원은 자기가 참석자인 회의, 비회원은 링크를 받은 그 회의 것만.
- 올리기는 그 회의의 참석자, 지우기는 올린 사람·회의 작성자·관리자.
- 언제나 '내려받기'로 내보낸다(브라우저가 열어서 실행하지 않게).
"""
import secrets
from urllib.parse import quote

from django.contrib import messages
from django.db.models import Sum
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.views.decorators.http import require_POST

from .models import Meeting, MeetingFile

FILE_MAX_BYTES = 20 * 1024 * 1024            # 파일 하나
MEETING_MAX_BYTES = 100 * 1024 * 1024        # 회의 하나에 붙는 전체
MEETING_MAX_FILES = 30
REQUEST_MAX_BYTES = 45 * 1024 * 1024         # 한 번에 올리는 합계 (웹 서버가 50MB에서 끊는다)
BLOCKED_KINDS = {'exe', 'msi', 'bat', 'cmd', 'com', 'scr', 'pif', 'cpl', 'dll', 'sys', 'vbs', 'vbe', 'js', 'jse', 'wsf', 'wsh',
                 'ps1', 'psm1', 'sh', 'jar', 'apk', 'app', 'lnk', 'reg', 'hta', 'html', 'htm', 'xhtml', 'svg', 'php', 'py', 'pl'}


def size_text(size):
    if size >= 1024 * 1024:
        return f'{size / 1024 / 1024:.1f}MB'
    return f'{max(1, round(size / 1024))}KB'


def kind_of(name):
    return name.rsplit('.', 1)[-1].lower() if '.' in name else ''


def clean_name(name):
    name = (name or '').replace('\\', '/').rsplit('/', 1)[-1]
    name = ''.join(ch for ch in name if ch.isprintable() and ch not in '<>:"|?*').strip(' .')
    if len(name) > 150:
        kind = kind_of(name)
        name = name[:150 - len(kind) - 1] + '.' + kind if kind else name[:150]
    return name or '첨부'


def can_delete(user, item):
    if not user.is_authenticated or (item.meeting.status == 'CLOSED' and not user.is_superuser):
        return False
    return bool(user.is_superuser or item.uploaded_by_id == user.pk or item.meeting.author_id == user.pk)


def file_rows(meeting, user=None, guest_key=''):
    """보기 화면에 뿌릴 첨부 목록."""
    rows = []
    for item in meeting.files.select_related('meeting'):
        rows.append({
            'pk': item.pk, 'name': item.name, 'size': size_text(item.size),
            'url': (reverse('material:meeting_guest_file', args=[guest_key, item.pk]) if guest_key
                    else reverse('material:meeting_file', args=[item.pk])),
            'can_delete': bool(user and not guest_key and can_delete(user, item)),
        })
    return rows


def add_files(meeting, uploads, user):
    """올라온 파일을 붙인다. (붙인 개수, 못 붙인 사유 목록)을 돌려준다."""
    used = meeting.files.aggregate(total=Sum('size'))['total'] or 0
    count = meeting.files.count()
    added, errors = 0, []
    for upload in uploads:
        name = clean_name(upload.name)
        if kind_of(name) in BLOCKED_KINDS:
            errors.append(f'{name}: 실행 파일·스크립트는 올릴 수 없습니다.')
        elif upload.size == 0:
            errors.append(f'{name}: 빈 파일입니다.')
        elif upload.size > FILE_MAX_BYTES:
            errors.append(f'{name}: 파일 하나는 {size_text(FILE_MAX_BYTES)}까지 올릴 수 있습니다.')
        elif used + upload.size > MEETING_MAX_BYTES:
            errors.append(f'{name}: 회의 하나에 붙일 수 있는 {size_text(MEETING_MAX_BYTES)}를 넘습니다.')
        elif count >= MEETING_MAX_FILES:
            errors.append(f'{name}: 첨부는 회의 하나에 {MEETING_MAX_FILES}개까지입니다.')
        else:
            size = upload.size
            upload.name = secrets.token_hex(16) + '.bin'          # 디스크에는 원래 이름·확장자를 남기지 않는다
            MeetingFile.objects.create(meeting=meeting, file=upload, name=name, size=size, uploaded_by=user)
            used, count, added = used + size, count + 1, added + 1
    return added, errors


def remove_file(item):
    item.file.delete(save=False)
    item.delete()


def remove_all(meeting):
    for item in meeting.files.all():
        item.file.delete(save=False)


def send(item):
    try:
        handle = item.file.open('rb')
    except (FileNotFoundError, OSError):
        raise Http404('파일이 없습니다.')
    response = FileResponse(handle, content_type='application/octet-stream')
    fallback = 'file.' + kind_of(item.name) if kind_of(item.name).isascii() and kind_of(item.name) else 'file'
    response['Content-Disposition'] = f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quote(item.name)}"
    response['Content-Length'] = item.size
    response['X-Content-Type-Options'] = 'nosniff'
    response['Cache-Control'] = 'private, no-store'
    response['Referrer-Policy'] = 'same-origin'
    return response


def _blocked(request, meeting):
    from .meetings import can_view
    if can_view(request.user, meeting):
        return None
    messages.error(request, '참석자만 볼 수 있는 회의입니다.')
    return redirect('material:meeting_list')


def _download(request, pk):
    item = get_object_or_404(MeetingFile.objects.select_related('meeting'), pk=pk)
    return _blocked(request, item.meeting) or send(item)


@require_POST
def _upload(request, pk):
    meeting = get_object_or_404(Meeting, pk=pk)
    blocked = _blocked(request, meeting)
    if blocked:
        return blocked
    uploads = request.FILES.getlist('files')
    if meeting.status == 'CLOSED' and not request.user.is_superuser:
        messages.error(request, '종결한 회의에는 첨부를 올릴 수 없습니다.')
    elif not uploads:
        messages.error(request, '올릴 파일을 골라 주세요.')
    else:
        added, errors = add_files(meeting, uploads, request.user)
        if added:
            messages.success(request, f'첨부 {added}개를 올렸습니다.')
        for error in errors:
            messages.error(request, error)
    return redirect(reverse('material:meeting_detail', args=[pk]) + '#files')


@require_POST
def _delete(request, pk):
    item = get_object_or_404(MeetingFile.objects.select_related('meeting'), pk=pk)
    meeting_id = item.meeting_id
    if can_delete(request.user, item):
        remove_file(item)
    else:
        messages.error(request, '올린 사람이나 회의 작성자만 지울 수 있습니다.')
    return redirect(reverse('material:meeting_detail', args=[meeting_id]) + '#files')


def _internal(view):
    def inner(request, *args, **kwargs):
        from .meetings import internal_required          # meetings가 이 모듈을 쓰므로 여기서 불러온다
        return internal_required(view)(request, *args, **kwargs)
    return inner


meeting_file = _internal(_download)
meeting_file_upload = _internal(_upload)
meeting_file_delete = _internal(_delete)
