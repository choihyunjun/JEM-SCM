"""예산 관리(업무포털 > 경영관리): 엑셀로 받은 한 해 경비 예산에서 쓴 금액을 빼 가며 남은 예산을 본다.

- 기초 예산: 「부서별 경비 예산 배포 자료」 엑셀을 올린다. 줄마다 계정·세목·세부항목과 1~12월 금액이 있다.
  같은 연도·팀을 다시 올리면 금액만 엑셀대로 바뀌고, 이미 넣은 사용 내역과 절감 목표는 그대로 둔다.
- 원가절감 목표: 줄마다 넣는다. 실행 예산 = 기초 예산 − 절감 목표.
  넣는 방식은 세 가지다. 금액 그대로 / 비율(기초 예산의 몇 %) / 일시납(다달이 낼 돈을 한 번에 내고 깎는 경우. 목표 = 기초 예산 − 일시납 금액).
  일시납 줄은 월별 표에서 실행 예산을 내는 달 한 칸에 몰아 보여 준다.
- 남은 예산 = 실행 예산 − 사용 금액.
- 상태: 사용이 기초 예산을 넘으면 '예산 초과', 절감 목표가 있는데 실행 예산을 넘으면 '절감 미달', 넘지 않으면 '목표 이내'.
- 경비 마감: 더 쓰지 않기로 한 줄을 마감하면 그때 남은 금액(기초 예산 − 집행액)이 절감 확정액으로 굳는다.
  마감한 줄은 잔액이 0이고 사용 입력·수정·절감 목표 변경이 막힌다(마감 취소 후 가능). 확정액이 목표에 못 미치면 '절감 미달'.
- 엑셀의 '예산관리제외항목'(사내소사장 잡급, 외주가공비 등)은 아래에 따로 묶고 위 합계에는 넣지 않는다.
- 금액은 모두 원 단위 정수다. 엑셀의 소수는 반올림한다.
- 본인 팀 예산만 보이고 입력된다. 사용자 부서와 엑셀의 '예산관리팀'을 견준다('생산기획팀' = '생산기획').
  이름이 다른 팀은 관리자가 [부서 연결]에서 부서나 사람을 이어 준다(budget_links.py).
  관리자(최고 관리자, '관리자' 권한 묶음)만 모든 팀을 본다.
"""
import re
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal

import openpyxl
from django.contrib import messages
from django.db import transaction
from django.db.models import Sum
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from orders.access import has_permission
from orders.decorators import wms_permission_required
from orders.models import UserProfile
from .models import BudgetLine, BudgetSpend, BudgetTeamLink

VIEW, EDIT = 'can_budget_view', 'can_budget_edit'
OVER, MISSED, WITHIN, SAVED = '예산 초과', '절감 미달', '목표 이내', '절감 확정'
RATE, LUMP = 'RATE', 'LUMP'      # 절감 목표 방식 (빈 값은 금액 그대로)
EXCLUDED_MARK = '예산관리제외'
COLUMNS = {
    '구분': 'mark', '자금코드': 'fund_code', '계정NO': 'account_no', '계정명': 'account_name',
    '세목NO': 'item_no', '세목명': 'item_name', '세부항목-1': 'detail1', '세부항목-2': 'detail2',
    '예산관리본부': 'division', '예산관리팀': 'team',
}
MONTH_HEAD = re.compile(r'^(\d{2,4})\s*[.년]\s*(\d{1,2})\s*월')
MAX_UPLOAD = 5 * 1024 * 1024


class BudgetFileError(Exception):
    pass


OTHER_TEAM_NOTE = '다른 팀 예산입니다. 본인 팀 예산만 다룰 수 있습니다.'


def team_key(name):
    """팀 이름을 견줄 때 쓰는 모양: 띄어쓰기와 끝의 '팀'을 뗀다 ('생산기획팀' = '생산기획')."""
    name = re.sub(r'\s+', '', name or '')
    return name[:-1] if name.endswith('팀') else name


def sees_all(user):
    profile = getattr(user, 'profile', None)
    return bool(user.is_superuser or (profile and profile.role == UserProfile.ROLE_ADMIN))


def team_filter(user):
    """이 사람이 다룰 수 있는 팀인지 가리는 함수. None이면 모든 팀(관리자).

    이름이 같은 팀, 관리자가 그 사람 부서에 이어 준 팀, 그 사람에게 직접 이어 준 팀을 본다.
    """
    if sees_all(user):
        return None
    key = team_key(getattr(getattr(user, 'profile', None), 'department', '') or '')
    linked = set()
    for link in BudgetTeamLink.objects.prefetch_related('users'):
        if (key and key in {team_key(name) for name in link.department_list()}) or any(person.pk == user.pk for person in link.users.all()):
            linked.add(link.team)
    return lambda team: bool((key and team_key(team) == key) or team in linked)


def may_touch(user, line):
    mine = team_filter(user)
    return mine is None or mine(line.team)


def _text(value):
    if value is None:
        return ''
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return str(value).strip()


def _won(value):
    return int(round(value)) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0


def parse_budget(file):
    """예산 엑셀을 읽는다. (연도, 줄 목록)을 돌려준다. 양식이 다르면 BudgetFileError."""
    try:
        book = openpyxl.load_workbook(file, data_only=True, read_only=True)
    except Exception:
        raise BudgetFileError('엑셀 파일(.xlsx)을 읽지 못했습니다.')
    year, rows = None, []
    for sheet in book.worksheets:
        fields, months = {}, {}
        for values in sheet.iter_rows(values_only=True):
            cells = [_text(value) for value in values]
            if not fields:
                names = [cell.replace(' ', '') for cell in cells]
                if '세목NO' not in names or '계정명' not in names:
                    continue
                for index, name in enumerate(names):
                    if name in COLUMNS:
                        fields[COLUMNS[name]] = index
                    found = MONTH_HEAD.match(name)
                    if found and 1 <= int(found.group(2)) <= 12:
                        head_year = int(found.group(1))
                        head_year += 2000 if head_year < 100 else 0
                        if year not in (None, head_year):
                            raise BudgetFileError('한 파일에 여러 연도가 섞여 있습니다.')
                        year = head_year
                        months[int(found.group(2))] = index
                if len(months) != 12:
                    raise BudgetFileError('1월부터 12월까지의 금액 칸을 찾지 못했습니다.')
                continue

            def cell(name):
                index = fields.get(name)
                return cells[index] if index is not None and index < len(cells) else ''

            if not cell('account_name') or not cell('item_name') or '합계' in (cell('account_no'), cell('account_name')):
                continue
            rows.append({
                'excluded': EXCLUDED_MARK in cell('mark').replace(' ', ''),
                **{name: cell(name) for name in ('fund_code', 'account_no', 'account_name', 'item_no', 'item_name',
                                                 'detail1', 'detail2', 'division', 'team')},
                'plan': [_won(values[months[m]]) if months[m] < len(values) else 0 for m in range(1, 13)],
            })
    if year is None:
        raise BudgetFileError('예산 양식이 아닙니다. 계정명·세목NO와 월별 금액 칸이 있어야 합니다.')
    if not rows:
        raise BudgetFileError('예산 줄이 하나도 없습니다.')
    return year, rows


def _key(source):
    get = source.get if isinstance(source, dict) else lambda name: getattr(source, name)
    return (get('account_no'), get('item_no'), get('detail1'), get('detail2'))


def target_of(line, budget):
    """줄의 절감 목표 금액. 비율·일시납은 기초 예산에서 계산한다(예산을 다시 올리면 따라 바뀐다)."""
    budget = max(budget, 0)
    if line.target_kind == RATE:
        return int((Decimal(budget) * line.target_rate / 100).quantize(Decimal('1'), rounding=ROUND_HALF_UP))
    if line.target_kind == LUMP:
        return max(budget - line.lump_amount, 0)
    return min(line.saving_target, budget)


def target_note(line):
    """절감 목표 옆에 적는 방식 표시."""
    if line.target_kind == RATE:
        return f'{line.target_rate.normalize():f}%'
    if line.target_kind == LUMP:
        return f'일시납 {line.lump_month}월'
    return ''


@transaction.atomic
def apply_budget(year, rows):
    """엑셀 내용을 저장한다. 같은 연도·팀의 줄은 계정·세목·세부항목으로 짝지어 금액만 바꾼다(사용 내역·절감 목표 유지).

    엑셀에서 빠진 줄은 사용 내역이 없으면 지우고, 있으면 예산 0으로 남긴다.
    """
    made = changed = removed = kept = 0
    for team in sorted({row['team'] for row in rows}):
        old = {}
        for line in BudgetLine.objects.filter(year=year, team=team).order_by('seq', 'id'):
            old.setdefault(_key(line), []).append(line)
        for seq, row in enumerate([row for row in rows if row['team'] == team], start=1):
            same = old.get(_key(row))
            line = same.pop(0) if same else BudgetLine(year=year)
            made, changed = made + (line.pk is None), changed + (line.pk is not None)
            for name, value in row.items():
                setattr(line, name, value)
            line.seq = seq
            line.saving_target = target_of(line, sum(line.plan))
            line.save()
        for line in (line for group in old.values() for line in group):
            if line.spends.exists():
                line.plan, line.saving_target, line.seq = [0] * 12, 0, 9000 + line.seq
                line.target_kind, line.target_rate, line.lump_amount, line.lump_month = '', 0, 0, 0
                line.save()
                kept += 1
            else:
                line.delete()
                removed += 1
    return {'made': made, 'changed': changed, 'removed': removed, 'kept': kept}


def status_of(budget, target, used):
    if used > budget:
        return OVER
    if target > 0:
        return MISSED if used > budget - target else WITHIN
    return ''


def money(value):
    """화면에 적는 금액. 음수는 회계 장부처럼 △를 붙인다."""
    return f'△{-value:,}' if value < 0 else f'{value:,}'


def _thousand(value, zero=''):
    """월별 표는 천원 단위. 0은 빈칸(zero로 바꿀 수 있다)."""
    value = int(round(value / 1000))
    return zero if value == 0 else (f'△{-value:,}' if value < 0 else f'{value:,}')


def base_month(year, today=None):
    """실적을 견줄 기준월: 지난 해는 12, 올해는 이번 달, 아직 오지 않은 해는 0."""
    today = today or timezone.localdate()
    return 12 if year < today.year else today.month if year == today.year else 0


def _cells(plan, used, month_now):
    """월별 표의 열두 칸. 기준월까지와 실적이 있는 달만 실적·차이를 적는다."""
    cells = []
    for index in range(12):
        done = index < month_now or used[index] != 0
        cells.append({
            'plan': _thousand(plan[index]), 'used': _thousand(used[index]) if done else '',
            'gap': _thousand(plan[index] - used[index]) if done else '',
            'done': done, 'over': done and used[index] > plan[index], 'now': index + 1 == month_now,
        })
    return cells


def _texts(row):
    row['rate'] = round(row['used'] * 100 / row['working'], 1) if row['working'] > 0 else None
    row['left_text'] = money(row['left'])
    row['gap_total'] = row['plan_total'] - row['used']                        # 펼친 표의 예산 잔액 합계 (월별 예산 − 집행액)
    row['gap_total_text'] = money(row['gap_total'])
    row['k'] = {'plan': _thousand(row['plan_total'], '0'), 'used': _thousand(row['used']), 'target': _thousand(row['target']),      # 월별 표는 천원 단위
                'left': _thousand(row['left'], '0'), 'gap': _thousand(row['plan_total'] - row['used'], '0')}
    return row


def _sum(rows, month_now=0):
    total = {name: sum(row[name] for row in rows) for name in ('budget', 'target', 'working', 'used', 'left', 'saved', 'plan_total')}
    plan = [sum(row['months'][index]['plan'] for row in rows) for index in range(12)]
    used = [sum(row['months'][index]['used'] for row in rows) for index in range(12)]
    total['cells'] = _cells(plan, used, month_now)
    total['blank'] = all(row['blank'] for row in rows)
    return _texts(total)


def _groups(rows, month_now):
    """계정별로 묶고 소계를 붙인다 (엑셀 순서 유지)."""
    groups = []
    for row in rows:
        name = row['line'].account_name
        if not groups or groups[-1]['account'] != name:
            groups.append({'account': name, 'rows': []})
        groups[-1]['rows'].append(row)
    for group in groups:
        group['sub'] = _sum(group['rows'], month_now)
        group['sub_label'] = f"{group['account']} 소계"
    return groups


def build_report(year, team='', today=None, teams=None):
    """그 해 예산 현황. 줄마다 기초 예산·절감 목표·실행 예산·집행액·잔액·상태와 월별 예산/실적.

    teams를 주면 그 팀들만 본다(본인 팀만 보는 사람). team은 그 안에서 한 팀을 고른 것.
    """
    month_now = base_month(year, today)
    lines = BudgetLine.objects.filter(year=year)
    if teams is not None:
        lines = lines.filter(team__in=teams)
    if team:
        lines = lines.filter(team=team)
    lines = list(lines.order_by('excluded', 'team', 'seq', 'id'))
    monthly, spent = {}, {}
    for spend in BudgetSpend.objects.filter(line__in=lines).select_related('user', 'user__profile').order_by('used_on', 'id'):
        monthly.setdefault(spend.line_id, [0] * 12)[spend.used_on.month - 1] += spend.amount
        spent.setdefault(spend.line_id, []).append(spend)
    rows = []
    for line in lines:
        plan = (list(line.plan) + [0] * 12)[:12]
        used_by_month = monthly.get(line.pk, [0] * 12)
        budget, used = sum(plan), sum(used_by_month)
        working = budget - line.saving_target
        closed = line.closed_at is not None
        lump = line.target_kind == LUMP and 1 <= line.lump_month <= 12
        if lump:      # 일시납: 다달이 나눠 잡힌 예산 대신, 내는 달에 실행 예산을 몰아 보여 준다
            plan = [working if index + 1 == line.lump_month else 0 for index in range(12)]
        saved = line.saved_amount if closed else 0
        if not closed:
            status = status_of(budget, line.saving_target, used)
        else:
            status = OVER if used > budget else SAVED if saved >= line.saving_target else MISSED
        rows.append(_texts({
            'line': line, 'budget': budget, 'target': line.saving_target, 'working': working, 'used': used,
            'left': 0 if closed else working - used, 'status': status,
            'closed': closed, 'saved': saved, 'closable': max(budget - used, 0), 'lump': lump,
            'target_note': target_note(line), 'target_short': '일시납' if lump else target_note(line), 'plan_total': sum(plan),
            'months': [{'month': index + 1, 'plan': plan[index], 'used': used_by_month[index],
                        'gap': plan[index] - used_by_month[index], 'gap_text': money(plan[index] - used_by_month[index])}
                       for index in range(12)],
            'cells': _cells(plan, used_by_month, month_now), 'spends': spent.get(line.pk, []),
            'blank': budget == 0 and used == 0,
            'search': ' '.join([line.account_no, line.account_name, line.item_no, line.item_name, line.detail1, line.detail2]).lower(),
        }))
        for spend in rows[-1]['spends']:                 # 사용 내역의 [복사]: 그 내역이 든 달의 댓글용 문구
            spend.copy_text = _comment(rows[-1], spend.used_on.month)
    managed = [row for row in rows if not row['line'].excluded]
    excluded = [row for row in rows if row['line'].excluded]
    total, excluded_total = _sum(managed, month_now), _sum(excluded, month_now)
    sections = [{'title': '', 'groups': _groups(managed, month_now), 'total': total, 'label': '합계'}]
    if excluded:
        sections.append({'title': '예산관리 제외 항목', 'groups': _groups(excluded, month_now), 'total': excluded_total, 'label': '제외 항목 합계'})
    return {
        'managed': managed, 'excluded': excluded, 'total': total, 'excluded_total': excluded_total,
        'sections': sections, 'month_now': month_now, 'months': list(range(1, 13)),
        'blank_count': sum(1 for row in rows if row['blank']),
        'alerts': sum(1 for row in managed if row['status'] in (OVER, MISSED)),
    }


def _years(user=None):
    """예산이 있는 연도. user를 주면 그 사람이 볼 수 있는 팀의 연도만."""
    mine = team_filter(user) if user is not None else None
    found = BudgetLine.objects.values_list('year', 'team').distinct()
    return sorted({year for year, team in found if mine is None or mine(team)}, reverse=True)


def _link_rows():
    from .budget_links import link_rows       # budget_links가 이 파일을 쓰므로 여기서 부른다
    return link_rows()


def _pick_year(request, years):
    try:
        year = int(request.GET.get('year') or request.POST.get('year') or 0)
    except ValueError:
        year = 0
    if year in years:
        return year
    this_year = timezone.localdate().year
    if this_year in years or not years:
        return this_year
    return min(years, key=lambda value: (abs(value - this_year), -value))


def _back(year, tab='', open_line=None):
    """예산 화면으로 돌아간다. open_line을 주면 장부에서 그 줄을 펼쳐 보여 준다."""
    tab = tab if tab in ('month', 'spend') else ''
    return redirect(f"{reverse('material:budget')}?year={year}" + (f'&tab={tab}' if tab else '')
                    + (f'&open={open_line}' if open_line and not tab else ''))


CLOSED_NOTE = '마감한 줄입니다. 마감을 취소한 뒤 고쳐 주세요.'


def _amount(text):
    """화면에서 받은 금액. 쉼표는 떼고, 정수가 아니면 None."""
    text = (text or '').replace(',', '').replace(' ', '')
    return int(text) if re.fullmatch(r'-?\d{1,13}', text) else None


@wms_permission_required(VIEW, EDIT)
def budget(request):
    years = _years(request.user)
    year = _pick_year(request, years)
    mine = team_filter(request.user)
    teams = sorted(set(BudgetLine.objects.filter(year=year).values_list('team', flat=True)))
    if mine is not None:      # 관리자가 아니면 본인 팀과 이어 받은 팀만
        teams = [name for name in teams if mine(name)]
    team = request.GET.get('team', '')
    team = team if team in teams else ''
    report = build_report(year, team, teams=None if mine is None else teams)
    spends = BudgetSpend.objects.filter(line__year=year).select_related('line', 'user', 'user__profile')
    if mine is not None:
        spends = spends.filter(line__team__in=teams)
    if team:
        spends = spends.filter(line__team=team)
    spend_total = spends.aggregate(total=Sum('amount'))['total'] or 0
    texts = {spend.pk: spend.copy_text for row in report['managed'] + report['excluded'] for spend in row['spends']}
    spends = list(spends)
    for spend in spends:
        spend.copy_text = texts.get(spend.pk, '')
    today = timezone.localdate()
    return render(request, 'material/budget.html', {
        'year': year, 'years': years, 'teams': teams, 'team': team, 'report': report, 'spends': spends,
        'spend_total': spend_total,
        'tab': request.GET.get('tab') if request.GET.get('tab') in ('month', 'spend') else '',
        'can_edit': has_permission(request.user, EDIT),
        'default_day': (today if today.year == year else date(year, 1, 1)).isoformat(),
        'has_lines': bool(report['managed'] or report['excluded']),
        'open_line': request.GET.get('open', ''),
        'link_rows': _link_rows() if mine is None else None,
        'own_only': mine is not None, 'own_department': getattr(getattr(request.user, 'profile', None), 'department', '') or '',
        'copy_text': request.session.pop(COPY_KEY, ''),      # 방금 넣은 사용 금액의 댓글용 문구 (한 번만)
    })


@require_POST
@wms_permission_required(EDIT)
def budget_upload(request):
    file = request.FILES.get('file')
    year = _pick_year(request, _years(request.user))
    if not file:
        messages.error(request, '올릴 엑셀 파일을 골라 주세요.')
        return _back(year)
    if file.size > MAX_UPLOAD or not file.name.lower().endswith('.xlsx'):
        messages.error(request, '5MB 이하의 .xlsx 파일만 올릴 수 있습니다.')
        return _back(year)
    try:
        year, rows = parse_budget(file)
    except BudgetFileError as error:
        messages.error(request, str(error))
        return _back(year)
    mine = team_filter(request.user)
    if mine is not None and any(not mine(row['team']) for row in rows):
        messages.error(request, '다른 팀 예산이 들어 있는 파일입니다. 본인 팀 예산만 올릴 수 있습니다.')
        return _back(year)
    done = apply_budget(year, rows)
    note = f"{year}년 예산 {done['made'] + done['changed']}줄을 올렸습니다 (새로 {done['made']}, 바뀜 {done['changed']}, 지움 {done['removed']})."
    if done['kept']:
        note += f" 엑셀에서 빠졌지만 사용 내역이 있는 {done['kept']}줄은 예산 0으로 남겼습니다."
    messages.success(request, note)
    return _back(year)


COPY_KEY = 'budget_copy_text'


def comment_text(line, month):
    """사용 입력 뒤 댓글에 붙여 넣을 문구: 그 달 예산·실적·잔액 (화면의 월별 실적과 같은 값)."""
    return _comment(_row_of(line), month)


def _comment(row, month):
    line, cell = row['line'], row['months'][month - 1]
    account = re.sub(r'\((제|판)\)\s*$', '', line.account_name).strip()
    detail = re.sub(r'\s*\((.+?)\)', r' / \1', (line.detail1 or line.item_name)).strip()      # 괄호 안 괄호는 '/'로: AI 구독 / 업무시스템 개발용
    title = f'{line.account_no} {account}' + (f'({detail})' if detail else '')
    return '\n'.join([title, f'{month}월예산 : {cell["plan"]:,}', f'실적 : {cell["used"]:,}', f'잔액 : {cell["gap_text"]}'])


def _row_of(line):
    report = build_report(line.year)
    return next(r for r in report['managed'] + report['excluded'] if r['line'].pk == line.pk)


@require_POST
@wms_permission_required(EDIT)
def budget_spend(request):
    """사용 금액을 넣는다. spend(이미 넣은 내역 번호)가 오면 그 내역을 고친다."""
    spend = get_object_or_404(BudgetSpend.objects.select_related('line'), pk=request.POST['spend']) if request.POST.get('spend') else None
    line = spend.line if spend else get_object_or_404(BudgetLine, pk=request.POST.get('line'))
    if not may_touch(request.user, line):
        messages.error(request, OTHER_TEAM_NOTE)
        return _back(line.year)
    if line.closed_at:
        messages.error(request, CLOSED_NOTE)
        return _back(line.year, request.POST.get('tab', ''), line.pk)
    amount = _amount(request.POST.get('amount'))
    note = request.POST.get('note', '').strip()[:200]
    try:
        used_on = datetime.strptime(request.POST.get('used_on', ''), '%Y-%m-%d').date()
    except ValueError:
        used_on = None
    name = f'{line.item_name} {line.detail1}'.strip()
    if not amount:
        messages.error(request, '사용 금액을 숫자로 넣어 주세요.')
    elif not used_on or used_on.year != line.year:
        messages.error(request, f'사용일은 {line.year}년 날짜여야 합니다.')
    elif spend:
        before = spend.amount
        spend.used_on, spend.amount, spend.note = used_on, amount, note
        spend.save(update_fields=['used_on', 'amount', 'note'])
        messages.success(request, f'{name} 사용 내역을 고쳤습니다 ({before:,}원 → {amount:,}원).')
        request.session[COPY_KEY] = comment_text(line, used_on.month)
    else:
        BudgetSpend.objects.create(line=line, used_on=used_on, amount=amount, user=request.user, note=note)
        messages.success(request, f'{name} 사용 {amount:,}원을 넣었습니다.')
        request.session[COPY_KEY] = comment_text(line, used_on.month)
    return _back(line.year, request.POST.get('tab', ''), line.pk)


@require_POST
@wms_permission_required(EDIT)
def budget_spend_delete(request, pk):
    spend = get_object_or_404(BudgetSpend.objects.select_related('line'), pk=pk)
    line = spend.line
    if not may_touch(request.user, line):
        messages.error(request, OTHER_TEAM_NOTE)
        return _back(line.year)
    if line.closed_at:
        messages.error(request, CLOSED_NOTE)
        return _back(line.year, request.POST.get('tab', 'spend'), line.pk)
    spend.delete()
    messages.success(request, f'사용 내역을 지웠습니다 ({spend.amount:,}원).')
    return _back(line.year, request.POST.get('tab', 'spend'), line.pk)


@require_POST
@wms_permission_required(EDIT)
def budget_target(request):
    """원가절감 목표를 정한다. kind: 빈 값=금액, RATE=비율(%), LUMP=일시납(낼 금액과 내는 달)."""
    line = get_object_or_404(BudgetLine, pk=request.POST.get('line'))
    kind = request.POST.get('kind', '')
    kind = kind if kind in (RATE, LUMP) else ''
    budget_sum = sum(line.plan or [])
    name = f'{line.item_name} {line.detail1}'.strip()
    rate, lump, month, error = Decimal(0), 0, 0, ''
    if not may_touch(request.user, line):
        messages.error(request, OTHER_TEAM_NOTE)
        return _back(line.year)
    if line.closed_at:
        error = CLOSED_NOTE
    elif kind == RATE:
        text = request.POST.get('rate', '').replace(' ', '').rstrip('%')
        rate = Decimal(text) if re.fullmatch(r'\d{1,3}(\.\d{1,2})?', text) else None
        if rate is None or not 0 < rate <= 100:
            error = '절감 비율은 0보다 크고 100 이하인 숫자(%)로 넣어 주세요.'
    elif kind == LUMP:
        lump = _amount(request.POST.get('lump'))
        try:
            month = int(request.POST.get('lump_month') or 0)
        except ValueError:
            month = 0
        if lump is None or lump < 0:
            error = '일시납 금액을 0 이상의 숫자로 넣어 주세요.'
        elif lump > budget_sum:
            error = f'일시납 금액이 기초 예산({budget_sum:,}원)보다 큽니다. 절감이 아닙니다.'
        elif not 1 <= month <= 12:
            error = '일시납 하는 달을 골라 주세요.'
    else:
        amount = _amount(request.POST.get('amount') or '0')
        if amount is None or amount < 0:
            error = '원가절감 목표금액을 0 이상의 숫자로 넣어 주세요.'
        elif amount > budget_sum:
            error = f'원가절감 목표는 기초 예산({budget_sum:,}원)보다 클 수 없습니다.'
        else:
            line.saving_target = amount
    if error:
        messages.error(request, error)
        return _back(line.year, '', line.pk)
    line.target_kind, line.target_rate, line.lump_amount, line.lump_month = kind, rate, lump, month
    line.saving_target = target_of(line, budget_sum)
    line.save(update_fields=['saving_target', 'target_kind', 'target_rate', 'lump_amount', 'lump_month'])
    how = f' ({target_note(line)})' if kind else ''
    messages.success(request, f'{name} 원가절감 목표를 {line.saving_target:,}원{how}으로 정했습니다.')
    return _back(line.year, '', line.pk)


@require_POST
@wms_permission_required(EDIT)
def budget_close(request):
    """경비 마감: 그 줄에서 남은 금액(기초 예산 − 집행액)을 절감 확정액으로 굳힌다. action=open이면 마감 취소."""
    line = get_object_or_404(BudgetLine, pk=request.POST.get('line'))
    name = f'{line.item_name} {line.detail1}'.strip()
    if not may_touch(request.user, line):
        messages.error(request, OTHER_TEAM_NOTE)
        return _back(line.year)
    if request.POST.get('action') == 'open':
        if line.closed_at:
            line.closed_at, line.closed_by, line.saved_amount = None, None, 0
            line.save(update_fields=['closed_at', 'closed_by', 'saved_amount'])
            messages.success(request, f'{name} 마감을 취소했습니다.')
    elif not line.closed_at:
        used = line.spends.aggregate(total=Sum('amount'))['total'] or 0
        line.saved_amount = max(sum(line.plan or []) - used, 0)
        line.closed_at, line.closed_by = timezone.now(), request.user
        line.save(update_fields=['closed_at', 'closed_by', 'saved_amount'])
        note = f'{name} 마감: 절감 확정 {line.saved_amount:,}원'
        if line.saving_target:
            gap = line.saved_amount - line.saving_target
            note += f' (목표 {line.saving_target:,}원' + (', 달성)' if gap >= 0 else f', {-gap:,}원 미달)')
        messages.success(request, note + '.')
    return _back(line.year, '', line.pk)
