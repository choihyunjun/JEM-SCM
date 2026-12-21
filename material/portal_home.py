"""[업무포털] 메인 페이지에 보여 줄 것. 화면 틀은 SCM 대시보드와 같다.

- figures: 숫자 띠 두 줄. 'today'(오늘 현황) 줄과 'check'(확인 필요) 줄.
- todo: 오늘 확인할 일 표 (건수가 있는 것만).
- meetings: 7일 안 내 회의 표.
- teams: 오른쪽 바로가기 (팀 이름 + 메뉴).

권한이 없는 팀의 것은 계산하지도, 보여 주지도 않는다. 한 팀의 집계가 실패해도 메인 페이지는 떠야 하므로 팀마다 따로 감싼다.
성형·금형 숫자(가동률, MT 필요)는 화면 코드(views.production_main)가 예전부터 계산하던 값을 그대로 받는다.
"""
import logging
from datetime import datetime, timedelta

from django.db.models import Q, Sum
from django.urls import reverse
from django.utils import timezone

from orders.access import has_permission

logger = logging.getLogger(__name__)

WEEKDAYS = '월화수목금토일'


def _link(name, url_name):
    return {'name': name, 'url': reverse(url_name)}


def _number(value):
    return f'{value:,}'


def _figure(home, row, label, value, sub='', state=''):
    """row: today · check, state: ''(보통) · warn · bad — 숫자 색을 정한다."""
    home['figures'][row].append({'label': label, 'value': value, 'sub': sub, 'state': state})


def _todo(home, team, what, url, note='', count=''):
    home['todo'].append({'team': team, 'what': what, 'note': note, 'count': count, 'url': url})


def _meetings(user, today, home):
    from .models import Meeting
    start = timezone.make_aware(datetime(today.year, today.month, today.day))
    mine = (Meeting.objects.filter(Q(author=user) | Q(attendees=user), status='PLANNED',
                                   meeting_at__gte=start, meeting_at__lt=start + timedelta(days=7))
            .distinct().order_by('meeting_at'))
    todays = 0
    for meeting in mine[:20]:
        when = timezone.localtime(meeting.meeting_at)
        url = reverse('material:meeting_detail', args=[meeting.pk])
        is_today = when.date() == today
        if is_today:
            todays += 1
            _todo(home, '회의실', f'오늘 {when:%H:%M} 회의', url, note=meeting.title)
        home['meetings'].append({'day': f'{when.month}/{when.day} ({WEEKDAYS[when.weekday()]})', 'time': f'{when:%H:%M}',
                                 'title': meeting.title, 'url': url, 'today': is_today})
    _figure(home, 'today', '오늘 회의', f'{_number(todays)}건', sub=f"7일 안 예정 {_number(len(home['meetings']))}건")
    home['teams'].append({'name': '회의실', 'links': [_link('회의 관리', 'material:meeting_list')]})


def _planning(user, today, home):
    links = []
    if has_permission(user, 'can_wms_customer_ship_view') or has_permission(user, 'can_wms_customer_ship_edit'):
        from .customer_shipping import CUSTOMER
        from .models import CustomerShipListRow
        rows = CustomerShipListRow.objects.filter(customer=CUSTOMER, ship_date=today)
        total = rows.aggregate(q=Sum('quantity'))['q'] or 0
        _figure(home, 'today', '오늘 경신 출하', f'{_number(rows.count())}줄', sub=f'{_number(total)} EA')
        links.append(_link('경신출하관리', 'material:customer_shipping'))
    if has_permission(user, 'can_portal_planning'):
        from . import resin_order
        report = resin_order.build_order_report(today.year, today.month, today)
        order_url = reverse('material:resin_order')
        need, late = report['need_count'], report['late_count']
        if need:
            _todo(home, '생산기획팀', '발주해야 할 원재료', order_url + '?state=need', count=f'{_number(need)}건')
        if late:
            _todo(home, '생산기획팀', '납기가 지난 원재료 발주', order_url + '?state=late', count=f'{_number(late)}건')
        _figure(home, 'check', '발주 필요 원재료', _number(need), sub=f'{today.month}월 사용 기준', state='bad' if need else '')
        _figure(home, 'check', '납기 지난 원재료 발주', _number(late), sub='입고 전 발주', state='warn' if late else '')
        links += [_link('원재료 발주', 'material:resin_order'), _link('시세·환율 조회', 'material:market_price')]
    if links:
        home['teams'].append({'name': '생산기획팀', 'links': links})


def _molding(user, today, home, molding_util, running, machines):
    if not has_permission(user, 'can_portal_molding'):
        return
    _figure(home, 'today', '오늘 가동 설비', f'{_number(running)}대', sub=f'전체 {_number(machines)}대')
    _figure(home, 'today', f'{today.month}월 설비가동률', f'{molding_util:g}%', sub=f'{today.year}년 {today.month}월 기준',
            state='' if molding_util >= 85 else 'warn' if molding_util >= 70 else 'bad')
    home['teams'].append({'name': '성형팀', 'links': [
        _link('성형 가동률 입력', 'material:molding_utilization'), _link('성형 가동률 조회', 'material:molding_analytics'),
        _link('성형 마스터', 'material:molding_master_list'), _link('원단위 중량 관리', 'material:resin_yield')]})


def _mold(user, home, mt_need, mold_total):
    if not has_permission(user, 'can_portal_mold'):
        return
    from .models import MoldRepairRequest
    waiting = MoldRepairRequest.objects.filter(status='REQUESTED').count()
    working = MoldRepairRequest.objects.exclude(status='COMPLETED').count()
    mt_url, repair_url = reverse('material:mold_mt_dashboard'), reverse('material:mold_repair_list')
    if mt_need:
        _todo(home, '금형팀', 'MT 주기가 된 금형', mt_url, count=f'{_number(mt_need)}건')
    if waiting:
        _todo(home, '금형팀', '접수를 기다리는 금형 수리 의뢰', repair_url, count=f'{_number(waiting)}건')
    _figure(home, 'check', 'MT 필요 금형', _number(mt_need), sub=f'등록 금형 {_number(mold_total)}개', state='bad' if mt_need else '')
    _figure(home, 'check', '진행 중 수리 의뢰', _number(working), sub=f'접수 대기 {_number(waiting)}건', state='warn' if waiting else '')
    home['teams'].append({'name': '금형팀', 'links': [
        _link('금형 유지보수 관리', 'material:mold_mt_dashboard'), _link('수리 의뢰/이력', 'material:mold_repair_list')]})


def _others(user, home):
    if has_permission(user, 'can_portal_common'):
        home['teams'].append({'name': '현장공통', 'links': [
            _link('공정 현품표 발행', 'material:process_tag_form'), _link('재고 조사 (QR)', 'material:stock_check'),
            _link('재고 조사 결과', 'material:stock_check_result')]})
    if has_permission(user, 'can_budget_view') or has_permission(user, 'can_budget_edit'):
        home['teams'].append({'name': '경영관리', 'links': [_link('예산 관리', 'material:budget')]})


def build(user, today, molding_util=0, molding_running=0, molding_machines=0, mt_need=0, mold_total=0):
    home = {'figures': {'today': [], 'check': []}, 'todo': [], 'meetings': [], 'teams': []}
    steps = (
        lambda: _meetings(user, today, home),
        lambda: _planning(user, today, home),
        lambda: _molding(user, today, home, molding_util, molding_running, molding_machines),
        lambda: _mold(user, home, mt_need, mold_total),
        lambda: _others(user, home),
    )
    for step in steps:
        try:
            step()
        except Exception:                                   # 한 팀의 집계가 실패해도 메인 페이지는 떠야 한다
            logger.exception('업무포털 메인: 팀 현황을 만들지 못했습니다')
    return home
