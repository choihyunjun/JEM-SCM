"""경신출하관리의 출하 마감: 출하가 끝난 날의 출하리스트를 잠가서 실수로 빼거나 넣지 못하게 한다.

마감은 사람이 누른다 (ERP 출고 반영 여부와 무관하다. ERP 전표는 지웠다 다시 넣는 일이 있어서 잠금 기준으로 쓰지 않는다).
마감한 날을 고치려면 [마감 해제]에서 본인 로그인 비밀번호와 사유를 넣어야 한다.
마감·해제, 그리고 출하리스트에서 줄을 뺀 일은 모두 기록으로 남는다 (올린 기록 탭).
"""
from django.contrib import messages
from django.views.decorators.http import require_POST

from orders.decorators import wms_permission_required
from .customer_shipping import CUSTOMER, EDIT, _back, _day, _items, _text, shipping_list
from .models import CustomerShipListClose, CustomerShipListEvent, CustomerShipListRow

UNCLOSED_SHOWN = 5              # 마감 안 된 지난 출하일 안내에 날짜를 몇 개까지 적을지
EVENTS_SHOWN = 100              # 올린 기록 탭에 보여 줄 기록 수
MIN_REASON = 2                  # 사유의 최소 글자 수


def closed_state(ship_date):
    """그날 출하리스트의 마감 기록. 마감하지 않았으면 None."""
    return (CustomerShipListClose.objects.filter(customer=CUSTOMER, ship_date=ship_date)
            .select_related('closed_by').first())


def record_event(ship_date, action, detail, user, reason=''):
    CustomerShipListEvent.objects.create(customer=CUSTOMER, ship_date=ship_date, action=action, detail=detail[:300],
                                         reason=reason[:200], user=user if getattr(user, 'pk', None) else None)


def unclosed_days(today):
    """출하리스트가 있는데 아직 마감하지 않은 지난 출하일. (전체 수, 최근 것부터 UNCLOSED_SHOWN개)"""
    closed = set(CustomerShipListClose.objects.filter(customer=CUSTOMER).values_list('ship_date', flat=True))
    days = [day for day in (CustomerShipListRow.objects.filter(customer=CUSTOMER, ship_date__lt=today)
                            .values_list('ship_date', flat=True).distinct().order_by('-ship_date'))
            if day not in closed]
    return len(days), days[:UNCLOSED_SHOWN]


def recent_events():
    return list(CustomerShipListEvent.objects.filter(customer=CUSTOMER).select_related('user')[:EVENTS_SHOWN])


@require_POST
@wms_permission_required(EDIT)
def customer_shipping_list_close(request):
    """출하 마감: 그날 출하리스트를 잠근다. 송장과 다른 곳이 있어도 막지 않고 기록에 적어 둔다."""
    ship_date = _day(request.POST.get('ship_date'))
    if ship_date is None:
        messages.error(request, '출하일을 확인해 주세요.')
        return _back('list')
    if closed_state(ship_date):
        messages.info(request, f'{ship_date:%Y-%m-%d} 출하리스트는 이미 마감되어 있습니다.')
        return _back('list', date=ship_date.isoformat())
    ship = shipping_list(ship_date, _items())
    if not ship['lines']:
        messages.error(request, f'{ship_date:%Y-%m-%d} 출하리스트가 비어 있어 마감할 수 없습니다.')
        return _back('list', date=ship_date.isoformat())
    if not ship['has_invoice']:
        check = '송장 올리기 전'
    elif ship['invoice_problems']:
        check = f"송장과 다른 곳 {ship['invoice_problems']}곳"
    else:
        check = '송장과 일치'
    CustomerShipListClose.objects.create(customer=CUSTOMER, ship_date=ship_date, closed_by=request.user)
    record_event(ship_date, 'close', f"{len(ship['lines'])}줄 · 수량 {ship['total_quantity']:,} · {check}", request.user)
    messages.success(request, f'{ship_date:%Y-%m-%d} 출하리스트를 마감했습니다 ({check}). '
                              '이제 줄을 넣거나 뺄 수 없고, 고치려면 [마감 해제]를 눌러야 합니다.')
    return _back('list', date=ship_date.isoformat())


@require_POST
@wms_permission_required(EDIT)
def customer_shipping_list_reopen(request):
    """마감 해제: 본인 로그인 비밀번호와 사유를 넣어야 풀린다."""
    ship_date = _day(request.POST.get('ship_date'))
    if ship_date is None:
        messages.error(request, '출하일을 확인해 주세요.')
        return _back('list')
    closed = closed_state(ship_date)
    if closed is None:
        messages.info(request, f'{ship_date:%Y-%m-%d} 출하리스트는 마감되어 있지 않습니다.')
        return _back('list', date=ship_date.isoformat())
    reason = _text(request.POST.get('reason'), 200) or ''
    if len(reason) < MIN_REASON:
        messages.error(request, '마감을 해제하는 사유를 적어 주세요. 해제하지 않았습니다.')
        return _back('list', date=ship_date.isoformat())
    if not request.user.check_password(request.POST.get('password') or ''):
        record_event(ship_date, 'denied', '비밀번호가 맞지 않아 마감 해제 실패', request.user, reason)
        messages.error(request, '비밀번호가 맞지 않습니다. 해제하지 않았습니다.')
        return _back('list', date=ship_date.isoformat())
    closed.delete()
    record_event(ship_date, 'reopen', '마감 해제', request.user, reason)
    messages.success(request, f'{ship_date:%Y-%m-%d} 출하리스트의 마감을 해제했습니다. 고친 뒤에는 다시 [출하 마감]을 눌러 주세요.')
    return _back('list', date=ship_date.isoformat())
