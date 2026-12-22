"""[업무포털] 사내 공지사항 쓰기·고치기·지우기. 목록과 읽기는 메인 페이지(material/portal_home.py)에 있다.

협력사도 보는 SCM 공지(orders.Notice)와 섞이지 않게 따로 둔다.
사내 직원은 누구나 쓸 수 있고, 고치기·지우기는 쓴 사람과 관리자만 한다.
"""
from django.contrib import messages
from django.http import HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect
from django.views.decorators.http import require_POST

from .meetings import internal_required
from .models import PortalNotice


def can_edit(user, notice):
    return user.is_superuser or notice.created_by_id == user.pk


@require_POST
@internal_required
def notice_save(request, pk=None):
    notice = get_object_or_404(PortalNotice, pk=pk) if pk else PortalNotice(created_by=request.user)
    if pk and not can_edit(request.user, notice):
        return HttpResponseForbidden('쓴 사람과 관리자만 고칠 수 있습니다.')
    title = request.POST.get('title', '').strip()[:200]
    if not title:
        messages.error(request, '공지 제목을 적어 주세요.')
        return redirect('material:production_main')
    notice.title = title
    notice.content = request.POST.get('content', '').strip()
    notice.is_important = bool(request.POST.get('is_important'))
    notice.save()
    messages.success(request, '공지를 고쳤습니다.' if pk else '공지를 올렸습니다.')
    return redirect('material:production_main')


@require_POST
@internal_required
def notice_delete(request, pk):
    notice = get_object_or_404(PortalNotice, pk=pk)
    if not can_edit(request.user, notice):
        return HttpResponseForbidden('쓴 사람과 관리자만 지울 수 있습니다.')
    notice.delete()
    messages.success(request, '공지를 지웠습니다.')
    return redirect('material:production_main')
