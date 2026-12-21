"""[업무포털] 메인 페이지에 보여 줄 것: 오늘 확인할 일과 팀별 현황.

들어온 사람이 "오늘 뭘 봐야 하지"에 답을 얻도록, 건수가 있는 것만 '확인할 일'에 올리고 나머지는 팀별 현황에 숫자 한두 개와 들어가는 길로 둔다.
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


def _link(name, url_name, query=''):
    return {'name': name, 'url': reverse(url_name) + query}


def _number(value):
    return f'{value:,}'


def _meetings(user, today, todo, teams):
    from .models import Meeting
    start = timezone.make_aware(datetime(today.year, today.month, today.day))
    mine = (Meeting.objects.filter(Q(author=user) | Q(attendees=user), status='PLANNED',
                                   meeting_at__gte=start, meeting_at__lt=start + timedelta(days=7))
            .distinct().order_by('meeting_at'))
    rows = list(mine[:20])
    todays = [m for m in rows if timezone.localtime(m.meeting_at).date() == today]
    url = reverse('material:meeting_list')
    for meeting in todays:
        todo.append({'what': f'오늘 {timezone.localtime(meeting.meeting_at):%H:%M} 회의', 'note': meeting.title,
                     'count': '', 'url': reverse('material:meeting_detail', args=[meeting.pk])})
    figures = [{'label': '오늘 회의', 'value': _number(len(todays)), 'unit': '건'},
               {'label': '7일 안 예정', 'value': _number(len(rows)), 'unit': '건'}]
    teams.append({'name': '회의실', 'figures': figures, 'links': [{'name': '회의 관리', 'url': url}]})


def _planning(user, today, todo, teams):
    links, figures = [], []
    if has_permission(user, 'can_portal_planning'):
        from . import resin_order
        report = resin_order.build_order_report(today.year, today.month, today)
        if report['need_count']:
            todo.append({'what': '발주해야 할 원재료', 'note': '', 'count': f"{_number(report['need_count'])}건",
                         'url': reverse('material:resin_order') + '?state=need'})
        if report['late_count']:
            todo.append({'what': '납기가 지난 원재료 발주', 'note': '', 'count': f"{_number(report['late_count'])}건",
                         'url': reverse('material:resin_order') + '?state=late'})
        figures.append({'label': '발주 필요 원재료', 'value': _number(report['need_count']), 'unit': '건'})
        links += [_link('원재료 발주', 'material:resin_order'), _link('시세·환율 조회', 'material:market_price')]
    if has_permission(user, 'can_wms_customer_ship_view') or has_permission(user, 'can_wms_customer_ship_edit'):
        from .customer_shipping import CUSTOMER
        from .models import CustomerShipListRow
        rows = CustomerShipListRow.objects.filter(customer=CUSTOMER, ship_date=today)
        figures.append({'label': '오늘 경신 출하', 'value': _number(rows.count()), 'unit': '줄',
                        'note': f"{_number(rows.aggregate(q=Sum('quantity'))['q'] or 0)} EA"})
        links.insert(0, _link('경신출하관리', 'material:customer_shipping'))
    if links:
        teams.append({'name': '생산기획팀', 'figures': figures, 'links': links})


def _mold(user, todo, teams, mt_need):
    if not has_permission(user, 'can_portal_mold'):
        return
    from .models import MoldRepairRequest
    waiting = MoldRepairRequest.objects.filter(status='REQUESTED').count()
    working = MoldRepairRequest.objects.exclude(status='COMPLETED').count()
    if mt_need:
        todo.append({'what': 'MT 주기가 된 금형', 'note': '', 'count': f'{_number(mt_need)}건', 'url': reverse('material:mold_mt_dashboard')})
    if waiting:
        todo.append({'what': '접수를 기다리는 금형 수리 의뢰', 'note': '', 'count': f'{_number(waiting)}건', 'url': reverse('material:mold_repair_list')})
    teams.append({'name': '금형팀',
                  'figures': [{'label': 'MT 필요 금형', 'value': _number(mt_need), 'unit': '건'},
                              {'label': '진행 중 수리 의뢰', 'value': _number(working), 'unit': '건'}],
                  'links': [_link('금형 유지보수 관리', 'material:mold_mt_dashboard'), _link('수리 의뢰/이력', 'material:mold_repair_list')]})


def _molding(user, teams, month, molding_util, running, machines):
    if not has_permission(user, 'can_portal_molding'):
        return
    teams.append({'name': '성형팀',
                  'figures': [{'label': f'{month}월 설비가동률', 'value': f'{molding_util:g}', 'unit': '%'},
                              {'label': '오늘 가동 설비', 'value': _number(running), 'unit': f'/ {_number(machines)}대'}],
                  'links': [_link('성형 가동률 입력', 'material:molding_utilization'), _link('성형 가동률 조회', 'material:molding_analytics'),
                            _link('성형 마스터', 'material:molding_master_list'), _link('원단위 중량 관리', 'material:resin_yield')]})


def _others(user, teams):
    if has_permission(user, 'can_portal_common'):
        teams.append({'name': '현장공통', 'figures': [],
                      'links': [_link('공정 현품표 발행', 'material:process_tag_form'), _link('재고 조사 (QR)', 'material:stock_check'),
                                _link('재고 조사 결과', 'material:stock_check_result')]})
    if has_permission(user, 'can_budget_view') or has_permission(user, 'can_budget_edit'):
        teams.append({'name': '경영관리', 'figures': [], 'links': [_link('예산 관리', 'material:budget')]})


def build(user, today, molding_util=0, molding_running=0, molding_machines=0, mt_need=0):
    """{'todo': [{what, note, count, url}], 'teams': [{name, figures: [{label, value, unit, note}], links: [{name, url}]}]}"""
    todo, teams = [], []
    steps = (
        lambda: _meetings(user, today, todo, teams),
        lambda: _planning(user, today, todo, teams),
        lambda: _molding(user, teams, today.month, molding_util, molding_running, molding_machines),
        lambda: _mold(user, todo, teams, mt_need),
        lambda: _others(user, teams),
    )
    for step in steps:
        try:
            step()
        except Exception:                                   # 한 팀의 집계가 실패해도 메인 페이지는 떠야 한다
            logger.exception('업무포털 메인: 팀 현황을 만들지 못했습니다')
    return {'todo': todo, 'teams': teams}
