"""ERP 발주 받아 두기 (조회만 한다. ERP에 쓰지 않는다).

ERP 발주는 '기간으로 발주서 목록 → 발주서마다 상세'로만 조회되어 화면을 열 때마다 부르기에는 느리다.
그래서 주기적으로 받아 ErpPurchaseOrder(발주서)·ErpPurchaseOrderLine(원재료 줄)에 저장하고, 화면은 저장된 것만 읽는다.

- 발주서는 모두 기억하되(다시 물을지 가리려고), 줄은 원재료(품번 ZR…)만 저장한다. 단가·금액은 저장하지 않는다.
- 상세를 다시 묻는 발주서: 처음 보는 것, ERP에서 고친 것(수정 시각이 달라짐), 아직 덜 들어온 원재료 줄이 있는 것.
  다 들어왔고 바뀌지 않은 발주서는 다시 묻지 않는다.
- ERP 조회가 실패한 발주서는 건드리지 않는다(빈 응답과 실패를 구분한다). 목록 조회가 실패하면 아무것도 바꾸지 않는다.
- 조회 기간 안에 있던 발주서가 ERP 목록에서 사라지면(삭제) 지운다.
- ERP 「발주마감처리」로 마감한 줄은 expireYn이 '0'으로 내려온다(2026-12-16 운영 조회로 확인: 마감일 expireDt, 사유 expireDc).
  마감한 줄은 valid=False로 저장하고 잔량으로 세지 않는다. 마감을 거는 API는 없어서 마감은 ERP 화면에서 한다.
"""
import logging
from datetime import date, datetime, timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from .models import ErpPurchaseOrder, ErpPurchaseOrderLine

logger = logging.getLogger(__name__)

HEADER_API = '/apiproxy/api20A02S00101'
DETAIL_API = '/apiproxy/api20A02S00102'
MATERIAL_PREFIX = 'ZR'
SYNC_MONTHS = 6             # 이 기간에 낸 발주서를 받는다
OPEN_DAYS = 365             # 이보다 오래된 발주의 잔량은 화면에서 세지 않는다 (끝내 안 들어온 옛 발주)


def _call(api, body):
    from .erp_api import call_erp_api
    return call_erp_api(api, body)


def _day(text):
    try:
        return datetime.strptime(str(text or '')[:8], '%Y%m%d').date()
    except ValueError:
        return None


def _number(value):
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def material_lines(details):
    """ERP 상세 응답에서 원재료 줄만 골라 저장할 값으로 바꾼다."""
    lines = []
    for row in details:
        part_no = str(row.get('itemCd') or '').strip().upper()
        if not part_no.startswith(MATERIAL_PREFIX):
            continue
        try:
            seq = int(float(row.get('poSq') or 0))
        except (TypeError, ValueError):
            continue
        lines.append({
            'seq': seq, 'part_no': part_no, 'quantity': _number(row.get('poQt')), 'received': _number(row.get('rcvQt')),
            'due_date': _day(row.get('dueDt')) or _day(row.get('shipreqDt')),
            'valid': str(row.get('expireYn', '1')).strip() != '0',
        })
    return lines


def sync(months=SYNC_MONTHS, today=None):
    """ERP 발주를 받아 저장한다. 결과 요약을 돌려준다."""
    today = today or timezone.localdate()
    start = today - timedelta(days=31 * months)
    ok, data, error = _call(HEADER_API, {'coCd': settings.ERP_COMPANY_CODE,
                                         'poDtFrom': start.strftime('%Y%m%d'), 'poDtTo': today.strftime('%Y%m%d')})
    if not ok:
        return {'ok': False, 'error': error or 'ERP 발주 목록 조회 실패'}
    headers = {str(h.get('poNb') or '').strip(): h for h in (data or {}).get('resultData') or [] if h.get('poNb')}
    known = {order.po_no: order for order in ErpPurchaseOrder.objects.all()}
    open_ids = set(ErpPurchaseOrderLine.objects.filter(open=True).values_list('order_id', flat=True))

    # 다시 물을 발주서: 처음 보는 것·고친 것·덜 들어온 줄이 있는 것 (기간 밖의 옛 발주라도 덜 들어왔으면 묻는다)
    targets = {}
    for po_no, header in headers.items():
        order = known.get(po_no)
        if order is None or order.erp_modified != str(header.get('modifyDt') or '') or order.pk in open_ids:
            targets[po_no] = header
    for order in known.values():
        if order.pk in open_ids and order.po_no not in targets and order.po_date >= today - timedelta(days=OPEN_DAYS):
            targets[order.po_no] = None

    result = {'ok': True, 'headers': len(headers), 'asked': 0, 'failed': 0, 'lines': 0, 'removed': 0}
    now = timezone.now()
    for po_no, header in targets.items():
        ok, data, error = _call(DETAIL_API, {'coCd': settings.ERP_COMPANY_CODE, 'poNb': po_no})
        result['asked'] += 1
        if not ok:
            result['failed'] += 1                     # 실패한 발주서는 저장된 것을 그대로 둔다
            logger.warning('ERP 발주 상세 조회 실패 (%s): %s', po_no, error)
            continue
        lines = material_lines((data or {}).get('resultData') or [])
        with transaction.atomic():
            order = known.get(po_no)
            if order is None:
                order = ErpPurchaseOrder(po_no=po_no, po_date=_day(header.get('poDt')) or today)
            if header is not None:
                order.po_date = _day(header.get('poDt')) or order.po_date
                order.vendor_code = str(header.get('trCd') or '').strip()
                order.erp_modified = str(header.get('modifyDt') or '')
            order.checked_at = now
            order.save()
            order.lines.all().delete()
            ErpPurchaseOrderLine.objects.bulk_create([
                ErpPurchaseOrderLine(order=order, open=line['valid'] and line['quantity'] - line['received'] > 0, **line)
                for line in lines])
        result['lines'] += len(lines)

    # ERP에서 지운 발주서: 조회 기간 안의 것인데 목록에 없다 (목록이 비어 오면 조회 이상으로 보고 지우지 않는다)
    if headers:
        gone = [order.pk for order in known.values() if order.po_date >= start and order.po_no not in headers]
        result['removed'] = len(gone)
        ErpPurchaseOrder.objects.filter(pk__in=gone).delete()
    ErpPurchaseOrder.objects.all().update(listed_at=now)        # 이 시각 기준으로 ERP와 맞췄다
    return result


def last_synced():
    """마지막으로 ERP 발주를 받은 시각. 받은 적이 없으면 None."""
    return ErpPurchaseOrder.objects.order_by('-listed_at').values_list('listed_at', flat=True).first()


def open_orders(part_nos, today=None):
    """아직 덜 들어온 원재료 발주. {품번: [{po_no, po_date, due_date, quantity, received, remaining}, …]} (납기 빠른 순)"""
    today = today or timezone.localdate()
    rows = (ErpPurchaseOrderLine.objects
            .filter(open=True, part_no__in=list(part_nos), order__po_date__gte=today - timedelta(days=OPEN_DAYS))
            .select_related('order'))
    found = {}
    for line in rows:
        found.setdefault(line.part_no, []).append({
            'po_no': line.order.po_no, 'po_date': line.order.po_date, 'due_date': line.due_date,
            'quantity': line.quantity, 'received': line.received, 'remaining': round(line.quantity - line.received, 4),
        })
    for lines in found.values():
        lines.sort(key=lambda r: (r['due_date'] or date.max, r['po_date'], r['po_no']))
    return found
