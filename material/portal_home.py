"""[업무포털] 메인 페이지에 보여 줄 것: 오늘 확인할 일과, 팀별 묶음(숫자 + 바로가기).

권한이 없는 팀의 것은 계산하지도, 보여 주지도 않는다. 한 팀의 집계가 실패해도 메인 페이지는 떠야 하므로 팀마다 따로 감싼다.
성형·금형 숫자(가동률, MT 필요)는 화면 코드(views.production_main)가 예전부터 계산하던 값을 그대로 받는다.
팀마다 색 이름(tone)을 하나 갖고, 화면 서식이 그 이름으로 카드·아이콘 색을 정한다.
"""
import logging
from datetime import datetime, timedelta

from django.db.models import Q, Sum
from django.urls import reverse
from django.utils import timezone

from orders.access import has_permission

logger = logging.getLogger(__name__)


def _link(name, url_name, icon, desc, query=''):
    return {'name': name, 'url': reverse(url_name) + query, 'icon': icon, 'desc': desc}


def _number(value):
    return f'{value:,}'


def _figure(label, value, unit, icon, sub='', state='', url=''):
    """state: ''(보통) · good · warn · bad — 숫자 색을 정한다."""
    return {'label': label, 'value': value, 'unit': unit, 'icon': icon, 'sub': sub, 'state': state, 'url': url}


def _team(teams, name, tone, icon, figures, links):
    teams.append({'name': name, 'tone': tone, 'icon': icon, 'figures': figures, 'links': links})


def _meetings(user, today, home):
    from .models import Meeting
    start = timezone.make_aware(datetime(today.year, today.month, today.day))
    mine = (Meeting.objects.filter(Q(author=user) | Q(attendees=user), status='PLANNED',
                                   meeting_at__gte=start, meeting_at__lt=start + timedelta(days=7))
            .distinct().order_by('meeting_at'))
    rows = list(mine[:20])
    url = reverse('material:meeting_list')
    todays = 0
    for meeting in rows:
        when = timezone.localtime(meeting.meeting_at)
        detail = reverse('material:meeting_detail', args=[meeting.pk])
        if when.date() == today:
            todays += 1
            home['todo'].append({'what': f'오늘 {when:%H:%M} 회의', 'note': meeting.title, 'count': '',
                                 'url': detail, 'icon': 'bi-people', 'tone': 'meet'})
    _team(home['teams'], '회의실', 'meet', 'bi-people',
          [_figure('오늘 회의', _number(todays), '건', 'bi-people', sub=f'7일 안 예정 {_number(len(rows))}건', url=url)],
          [_link('회의 관리', 'material:meeting_list', 'bi-people', '회의 소집 / 회의록 / 후속업무')])


def _planning(user, today, home):
    links, figures = [], []
    if has_permission(user, 'can_portal_planning'):
        from . import resin_order
        report = resin_order.build_order_report(today.year, today.month, today)
        order_url = reverse('material:resin_order')
        if report['need_count']:
            home['todo'].append({'what': '발주해야 할 원재료', 'note': '', 'count': _number(report['need_count']),
                                 'url': order_url + '?state=need', 'icon': 'bi-cart-plus', 'tone': 'plan'})
        if report['late_count']:
            home['todo'].append({'what': '납기가 지난 원재료 발주', 'note': '', 'count': _number(report['late_count']),
                                 'url': order_url + '?state=late', 'icon': 'bi-alarm', 'tone': 'plan'})
        figures.append(_figure('발주 필요 원재료', _number(report['need_count']), '건', 'bi-cart-plus',
                               sub=f"납기 지남 {_number(report['late_count'])}건",
                               state='bad' if report['need_count'] else 'good', url=order_url))
        links += [_link('원재료 발주', 'material:resin_order', 'bi-cart-plus', '필요량 / 발주 / 입고 예정'),
                  _link('시세·환율 조회', 'material:market_price', 'bi-graph-up', '환율 / 금·은 / 동 시세')]
    if has_permission(user, 'can_wms_customer_ship_view') or has_permission(user, 'can_wms_customer_ship_edit'):
        from .customer_shipping import CUSTOMER
        from .models import CustomerShipListRow
        rows = CustomerShipListRow.objects.filter(customer=CUSTOMER, ship_date=today)
        total = rows.aggregate(q=Sum('quantity'))['q'] or 0
        figures.append(_figure('오늘 경신 출하', _number(rows.count()), '줄', 'bi-truck', sub=f'{_number(total)} EA',
                               url=reverse('material:customer_shipping')))
        links.insert(0, _link('경신출하관리', 'material:customer_shipping', 'bi-truck', '출하리스트 / 출하 현황 / 해외출하'))
    if links:
        _team(home['teams'], '생산기획팀', 'plan', 'bi-clipboard-data', figures, links)


def _molding(user, today, home, molding_util, running, machines):
    if not has_permission(user, 'can_portal_molding'):
        return
    state = 'good' if molding_util >= 85 else 'warn' if molding_util >= 70 else 'bad'
    url = reverse('material:molding_analytics')
    _team(home['teams'], '성형팀', 'molding', 'bi-gear',
          [_figure(f'{today.month}월 설비가동률', f'{molding_util:g}', '%', 'bi-speedometer2', sub=f'{today.year}년 {today.month}월 기준', state=state, url=url),
           _figure('오늘 가동 설비', _number(running), '대', 'bi-gear', sub=f'전체 {_number(machines)}대', url=url)],
          [_link('성형 가동률 입력', 'material:molding_utilization', 'bi-pencil-square', '일별 성형기 가동 현황 입력'),
           _link('성형 가동률 조회', 'material:molding_analytics', 'bi-bar-chart-line', 'KPI / 차트 / 분석 대시보드'),
           _link('성형 마스터', 'material:molding_master_list', 'bi-list-ul', '성형기 호기 / 금형 매핑 관리'),
           _link('원단위 중량 관리', 'material:resin_yield', 'bi-droplet-half', '품목별 원재료 사용량')])


def _mold(user, home, mt_need, mold_total):
    if not has_permission(user, 'can_portal_mold'):
        return
    from .models import MoldRepairRequest
    waiting = MoldRepairRequest.objects.filter(status='REQUESTED').count()
    working = MoldRepairRequest.objects.exclude(status='COMPLETED').count()
    mt_url, repair_url = reverse('material:mold_mt_dashboard'), reverse('material:mold_repair_list')
    if mt_need:
        home['todo'].append({'what': 'MT 주기가 된 금형', 'note': '', 'count': _number(mt_need), 'url': mt_url,
                             'icon': 'bi-wrench', 'tone': 'mold'})
    if waiting:
        home['todo'].append({'what': '접수를 기다리는 금형 수리 의뢰', 'note': '', 'count': _number(waiting), 'url': repair_url,
                             'icon': 'bi-tools', 'tone': 'mold'})
    _team(home['teams'], '금형팀', 'mold', 'bi-wrench',
          [_figure('MT 필요 금형', _number(mt_need), '건', 'bi-exclamation-triangle', sub=f'등록 금형 {_number(mold_total)}개',
                   state='bad' if mt_need else 'good', url=mt_url),
           _figure('진행 중 수리 의뢰', _number(working), '건', 'bi-tools', sub=f'접수 대기 {_number(waiting)}건', url=repair_url)],
          [_link('금형 유지보수 관리', 'material:mold_mt_dashboard', 'bi-wrench', 'MT 현황 / 숏트수 관리 / ERP 동기화'),
           _link('수리 의뢰/이력', 'material:mold_repair_list', 'bi-tools', '수리 의뢰 접수 / 진행 / 이력')])


def _others(user, home):
    if has_permission(user, 'can_portal_common'):
        _team(home['teams'], '현장공통', 'common', 'bi-qr-code', [],
              [_link('공정 현품표 발행', 'material:process_tag_form', 'bi-qr-code', '공정 이동 현품표 QR 라벨 생성'),
               _link('재고 조사 (QR)', 'material:stock_check', 'bi-upc-scan', 'QR 스캔으로 실물 재고 확인'),
               _link('재고 조사 결과', 'material:stock_check_result', 'bi-clipboard-data', '재고 조사 이력 및 결과 조회')])
    if has_permission(user, 'can_budget_view') or has_permission(user, 'can_budget_edit'):
        _team(home['teams'], '경영관리', 'budget', 'bi-cash-coin', [],
              [_link('예산 관리', 'material:budget', 'bi-cash-coin', '예산 장부 / 월별 실적 / 사용 내역')])


def build(user, today, molding_util=0, molding_running=0, molding_machines=0, mt_need=0, mold_total=0):
    """todo: 오늘 확인할 일 [{what, note, count, url, icon, tone}] · teams: 팀별 숫자와 바로가기 [{name, tone, icon, figures, links}]"""
    home = {'todo': [], 'teams': []}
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
