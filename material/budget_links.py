"""예산 관리의 부서 연결: 엑셀의 예산관리팀을 어느 계정 부서·어느 사람이 보는지 관리자가 정한다.

- 이름이 같은 부서는 따로 정하지 않아도 본다('생산기획팀' = '생산기획').
- 이름이 다른 팀(예: '생산2(성형)')은 여기서 부서나 사람을 골라 이어 준다.
- 부서로 이으면 그 부서 사람 모두, 사람으로 이으면 그 사람만 본다.
"""
from django.contrib import messages
from django.contrib.auth.models import User
from django.db import transaction
from django.db.models import Q
from django.http import HttpResponseForbidden
from django.shortcuts import redirect
from django.urls import reverse
from django.views.decorators.http import require_POST

from orders.decorators import wms_permission_required
from orders.signup import DEPARTMENTS
from .budget import EDIT, VIEW, sees_all, team_key
from .models import BudgetLine, BudgetTeamLink


def _departments():
    """고를 수 있는 계정 부서: 가입 신청 목록 + 지금 직원 계정에 들어 있는 부서."""
    used = User.objects.filter(is_active=True).exclude(profile__role='VENDOR').values_list('profile__department', flat=True)
    names = list(DEPARTMENTS)
    for name in sorted({(value or '').strip() for value in used} - {''}):
        if team_key(name) not in {team_key(known) for known in names}:
            names.append(name)
    return names


def _people():
    """고를 수 있는 사람: 예산 권한이 있는 내부 직원."""
    users = (User.objects.filter(is_active=True, is_superuser=False)
             .filter(Q(**{f'profile__{VIEW}': True}) | Q(**{f'profile__{EDIT}': True}))
             .exclude(profile__role='VENDOR').select_related('profile').order_by('profile__department', 'username'))
    return [{'id': user.pk, 'name': user.profile.display_name or user.get_full_name() or user.username,
             'department': user.profile.department or ''} for user in users]


def link_rows():
    """[부서 연결] 창에 그릴 줄: 예산관리팀마다 부서 칸과 사람 칸."""
    links = {link.team: link for link in BudgetTeamLink.objects.prefetch_related('users')}
    teams = sorted(set(BudgetLine.objects.values_list('team', flat=True).distinct()) | set(links))
    departments, people = _departments(), _people()
    rows = []
    for team in teams:
        link = links.get(team)
        chosen = {team_key(name) for name in link.department_list()} if link else set()
        picked = {user.pk for user in link.users.all()} if link else set()
        rows.append({
            'team': team,
            'departments': [{'name': name, 'auto': team_key(name) == team_key(team), 'on': team_key(name) in chosen} for name in departments],
            'people': [dict(person, on=person['id'] in picked) for person in people],
            'count': len(chosen) + len(picked),
        })
    return rows


@require_POST
@wms_permission_required(VIEW, EDIT)
def budget_links(request):
    if not sees_all(request.user):
        return HttpResponseForbidden('관리자만 부서 연결을 바꿀 수 있습니다.')
    teams = request.POST.getlist('team')
    known = set(_departments())
    allowed = {person['id'] for person in _people()}
    with transaction.atomic():
        for index, team in enumerate(teams):
            team = team.strip()[:100]
            if not team:
                continue
            departments = [name for name in request.POST.getlist(f'dept_{index}') if name in known and team_key(name) != team_key(team)]
            people = [int(value) for value in request.POST.getlist(f'user_{index}') if value.isdigit() and int(value) in allowed]
            if not departments and not people:
                BudgetTeamLink.objects.filter(team=team).delete()
                continue
            link, _ = BudgetTeamLink.objects.get_or_create(team=team)
            link.departments = '\n'.join(departments)
            link.save()
            link.users.set(people)
    messages.success(request, '부서 연결을 저장했습니다.')
    year = request.POST.get('year', '')
    return redirect(reverse('material:budget') + (f'?year={year}' if year.isdigit() else ''))
