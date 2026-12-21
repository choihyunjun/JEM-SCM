"""[업무포털] 회의 설정: 부문과 그 부문의 고정 안건.

회의를 소집할 때 양식 목록의 '부문별 회의'에서 부문을 고르면 그 부문의 고정 안건이 안건 줄에 들어간다(소집 화면). 고른 부문은 Meeting.section 에 남는다.
목록은 관리자가 「회의 관리」 화면의 「회의 설정」에서 고친다. 화면은 목록 전체를 한 덩어리(JSON)로 보내고, 여기서 걸러 통째로 바꿔 넣는다.
이미 소집한 회의의 안건은 그 회의에 따로 저장돼 있으므로, 여기서 고쳐도 바뀌지 않는다.
"""
import json

from django.contrib import messages
from django.db import transaction
from django.http import HttpResponseForbidden
from django.shortcuts import redirect, render

from .models import MeetingTopicPreset

MAX_GROUPS = 30
# 처음 깔아 두는 목록 (마이그레이션 0099 가 같은 내용을 넣는다). 테스트는 마이그레이션을 돌리지 않아 이것으로 채운다
DEFAULTS = [
    ('생산부문', ['가동률 계획대비 실적', '불량률 계획대비 실적', '불량이슈 현황']),
    ('영업부문', ['릴레이 단가인하 방어 추진현황', 'RFQ 진척현황']),
    ('연구부문', ['현재 연구개발 진행 현황', '연구개발 이슈사항', '추가비용발생 안건', '양산품 개선활동 현황']),
    ('공통', ['출장 및 내방객 현황']),
]
MAX_TITLES = 40


def groups():
    """[(부문, [안건, ...])] 등록한 순서대로"""
    found = {}
    for group, title in MeetingTopicPreset.objects.values_list('group', 'title'):
        found.setdefault(group, []).append(title)
    return list(found.items())


def posted_groups(raw):
    """화면이 보낸 목록을 걸러 낸다. 이름 없는 부문·빈 안건·겹치는 것은 버린다. 알 수 없는 모양이면 None."""
    try:
        data = json.loads(raw or '')
    except ValueError:
        return None
    if not isinstance(data, list):
        return None
    result, seen = [], set()
    for entry in data[:MAX_GROUPS]:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get('name') or '').strip()[:60]
        if not name or name in seen:
            continue
        seen.add(name)
        titles = []
        for title in (entry.get('titles') if isinstance(entry.get('titles'), list) else [])[:MAX_TITLES]:
            title = str(title or '').strip()[:200]
            if title and title not in titles:
                titles.append(title)
        if titles:
            result.append((name, titles))
    return result


def save_groups(wanted):
    with transaction.atomic():
        MeetingTopicPreset.objects.all().delete()
        MeetingTopicPreset.objects.bulk_create([
            MeetingTopicPreset(group=name, title=title, position=position)
            for position, (name, title) in enumerate((name, title) for name, titles in wanted for title in titles)])


def meeting_presets(request):
    from .meetings import internal_required               # meetings 가 이 모듈을 쓰므로 여기서 가져온다

    @internal_required
    def page(request):
        if not request.user.is_superuser:
            return HttpResponseForbidden('관리자만 볼 수 있습니다.')
        if request.method == 'POST':
            wanted = posted_groups(request.POST.get('groups'))
            if wanted is None:
                messages.error(request, '보낸 내용을 읽지 못했습니다. 다시 시도해 주세요.')
            else:
                save_groups(wanted)
                messages.success(request, '회의 설정을 저장했습니다.')
            return redirect('material:meeting_presets')
        return render(request, 'material/meeting_presets.html', {
            'groups': [{'name': name, 'titles': titles} for name, titles in groups()]})
    return page(request)
