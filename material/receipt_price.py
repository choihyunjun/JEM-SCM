"""입고 내역 조회의 단가 재반영 미리 보기.

단가 재반영은 ERP 입고를 지우고 새 단가로 다시 등록하는 작업이라, 누르기 전에 무엇이 바뀌는지 보여 준다.
입고 건마다 '지금 ERP에 등록된 단가 → 지금 통합단가 → 차액'을 계산하고, 바꿀 필요가 없거나 바꿀 수 없는 건은
이유와 함께 제외 대상으로 표시한다. 여기서는 조회만 하고 아무것도 바꾸지 않는다 (적용은 views.reregister_erp_price).
"""
import json
from decimal import Decimal

from django.contrib.auth.decorators import login_required
from django.http import JsonResponse
from django.views.decorators.http import require_POST

from orders.decorators import wms_permission_required
from .models import MaterialTransaction

MAX_ROWS = 200


RECENT_TRIES = 3


def recent_receipt_price(trx):
    """같은 품번·같은 공급처로 ERP에 등록된 가장 최근 입고의 단가. 없으면 None.

    단가는 그 입고의 ERP 전표에서 지금 값을 읽는다(ERP에서 고친 단가도 그대로 따라온다). ERP 조회가 안 되면
    SCM이 그 입고를 등록할 때 보낸 단가를 쓴다. 조회만 하고 아무것도 바꾸지 않는다.
    Returns: {'price', 'vat', 'date', 'erp_no', 'source'} 또는 None
    """
    from .erp_api import fetch_erp_incoming_detail
    from .views import _last_erp_unit_price

    if not trx.vendor_id:
        return None
    earlier = (MaterialTransaction.objects
               .filter(part=trx.part, vendor_id=trx.vendor_id, erp_incoming_no__startswith='RV',
                       transaction_type__in=('IN_MANUAL', 'IN_SCM', 'IN_ERP', 'TRANSFER'))
               .exclude(pk=trx.pk).order_by('-date', '-pk')[:RECENT_TRIES])
    for other in earlier:
        number, sequence = other.erp_incoming_no, None
        if other.transaction_type == 'IN_ERP' and '-' in number:      # ERP에서 온 입고는 '입고번호-순번'으로 적혀 있다
            number, sequence = number.rsplit('-', 1)
        found = {'date': f'{other.date:%Y-%m-%d}', 'erp_no': number}
        try:
            ok, lines, _error = fetch_erp_incoming_detail(number)
        except Exception:
            ok, lines = False, None
        for line in (lines or []) if ok else []:
            if line.get('itemCd') != trx.part.part_no or (sequence and str(line.get('rcvSq')) != sequence):
                continue
            try:
                price, vat = float(line.get('rcvUm') or 0), float(line.get('vatUm') or 0)
            except (TypeError, ValueError):
                continue
            if price > 0:
                return dict(found, price=price, vat=vat or None, source='ERP')
        recorded = _last_erp_unit_price(other)
        if recorded:
            return dict(found, price=recorded, vat=None, source='SCM 기록')
    return None


def preview_row(trx, prices, recents=None):
    """입고 1건의 미리 보기. prices는 (품번, 거래처코드)별 통합단가를 한 번만 조회하려는 묶음이다.

    recents(묶음)를 주면 최근 입고단가도 같이 찾아 넣는다."""
    from .erp_api import fetch_erp_item_price
    from .late_defect import erp_receipt_quantity
    from .views import _last_erp_unit_price, _price_target

    row = {'id': trx.pk, 'part_no': trx.part.part_no, 'date': f'{trx.date:%Y-%m-%d}', 'quantity': None,
           'current': None, 'new': None, 'diff': None, 'status': 'blocked', 'note': ''}
    is_inspection_move = trx.transaction_type == 'TRANSFER' and (
        trx.source_incoming_id or '수입검사' in (trx.remark or ''))
    if trx.transaction_type in ('IN_ERP', 'RCV_ERP'):
        row['note'] = 'ERP에서 들어온 입고는 ERP에서 수정합니다.'
        return row
    if trx.transaction_type not in ('IN_MANUAL', 'IN_SCM') and not is_inspection_move:
        row['note'] = '입고 건이 아닙니다.'
        return row
    try:
        target, _origin, _order_no, _order_seq = _price_target(trx)
        vendor = target.vendor
        if not vendor or not vendor.erp_code:
            raise ValueError('공급처에 ERP 거래처 코드가 없습니다.')
        quantity = erp_receipt_quantity(target)
        if quantity <= 0:
            raise ValueError('ERP에 등록할 양품 수량이 없습니다.')
    except ValueError as exc:
        row['note'] = str(exc)
        return row

    key = (target.part.part_no, vendor.erp_code)
    if key not in prices:
        prices[key] = fetch_erp_item_price(*key)[0]
    new, current = prices[key], _last_erp_unit_price(target)
    row.update(quantity=float(quantity), current=current, new=new or None, registered=bool(target.erp_incoming_no))
    if recents is not None:
        if target.pk not in recents:
            recents[target.pk] = recent_receipt_price(target)
        row['recent'] = recents[target.pk]
    if not new or new <= 0:
        row.update(status='no_price', note='통합단가 미등록')
    elif not target.erp_incoming_no:
        row.update(status='new', note='ERP 미등록 건: 이 단가로 새로 등록합니다.')
    elif current is None:
        row.update(status='unknown', note='현재 ERP 단가 기록이 없어 비교할 수 없습니다.')
    elif Decimal(str(current)) == Decimal(str(new)):
        row.update(status='same', note='변동 없음')
    else:
        diff = (Decimal(str(new)) - Decimal(str(current))) * Decimal(str(quantity))
        row.update(status='change', diff=float(diff))
    return row


@login_required
@wms_permission_required('can_wms_incoming_process')
@require_POST
def price_preview(request):
    try:
        body = json.loads(request.body)
        ids = [int(value) for value in body.get('ids', [])][:MAX_ROWS]
        recents = {} if body.get('recent') else None      # 상세 창에서만 최근 입고단가를 같이 찾는다
    except (ValueError, TypeError, AttributeError):
        return JsonResponse({'success': False, 'error': '요청을 확인할 수 없습니다.'}, status=400)
    found = {trx.pk: trx for trx in MaterialTransaction.objects.filter(pk__in=ids)
             .select_related('part', 'vendor', 'warehouse_to', 'source_incoming')}
    prices, rows = {}, []
    for pk in ids:
        if pk in found:
            try:
                rows.append(preview_row(found[pk], prices, recents))
            except Exception as exc:  # ERP 조회 장애 등: 그 건만 제외로 표시하고 나머지는 계속 보여 준다
                rows.append({'id': pk, 'part_no': found[pk].part.part_no, 'date': f'{found[pk].date:%Y-%m-%d}',
                             'quantity': None, 'current': None, 'new': None, 'diff': None,
                             'status': 'blocked', 'note': f'조회 실패: {exc}'[:120]})
    return JsonResponse({'success': True, 'rows': rows})
