"""원재료 발주 화면 「낸 발주」 탭: 이 화면에서 ERP에 등록한 원재료 발주를 취소하거나 수량·납기를 고친다.

- API로 등록한 발주는 ERP 화면에서 고칠 수 없어서(2026-12-16 사용자 확인) 여기서 고친다.
- ERP에는 발주를 고치는 API가 없다. 지우는 API(발주서 통째로 / 줄 하나)와 줄을 더하는 API만 있다.
  그래서 수량·납기 수정은 '같은 단가로 새 줄을 더한 뒤 옛 줄을 지운다'. 거꾸로 하면 중간에 끊겼을 때 발주가 사라진다.
  새 줄은 들어갔는데 옛 줄을 못 지우면 '확인 필요'로 남기고 두 줄이 다 보이게 둔다(옛 줄은 [줄 삭제]로 지운다).
- 이 화면에서 등록한 발주(ErpPurchaseOrderRequest 완료)만 다룬다. ERP 화면에서 넣은 발주는 ERP에서 고친다.
- 입고가 하나라도 들어온 줄·마감한 줄은 건드리지 않는다. 판단은 저장된 값이 아니라 그때 ERP에서 다시 읽은 값으로 한다.
- 단가는 ERP에서 읽어 그대로 넘길 뿐 저장·표시하지 않는다.
- 권한은 발주 등록과 같다(erp_po_register.can_register).
"""
import json
import logging
from django.conf import settings
from django.db import IntegrityError, transaction
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.http import require_POST

from orders.decorators import wms_permission_required
from orders.models import Part, Vendor
from .erp_po_register import VAT_RATE, can_register
from .erp_purchase_orders import DETAIL_API, HEADER_API, _day, _number
from .models import ErpPurchaseOrder, ErpPurchaseOrderChange, ErpPurchaseOrderLine, ErpPurchaseOrderRequest

logger = logging.getLogger(__name__)

DELETE_API = '/apiproxy/api20A02D00101'        # 발주정보 삭제 (발주서 통째로)
DELETE_LINE_API = '/apiproxy/api20A02D00102'   # 발주정보 디테일 개별 삭제
ADD_LINE_API = '/apiproxy/api20A02I00102'      # 발주정보 디테일 추가 등록
NO_REPLY = 'ERP 응답을 받지 못했습니다. ERP 발주를 다시 받은 뒤(매시 37분) 이 화면에서 확인해 주세요'


def _call(api, body):
    from .erp_api import call_erp_api
    return call_erp_api(api, body)


def _seq(row):
    try:
        return int(float(row.get('poSq') or 0))
    except (TypeError, ValueError):
        return 0


def line_state(line):
    if not line.valid:
        return '마감'
    if line.received >= line.quantity:
        return '입고 끝'
    return '일부 입고' if line.received > 0 else '입고 전'


def scm_orders():
    """이 화면에서 등록했고 아직 덜 들어온 줄이 있는 발주서 (최근 발주부터)."""
    made = {}
    for request in (ErpPurchaseOrderRequest.objects.filter(status=ErpPurchaseOrderRequest.DONE).exclude(po_no='')
                    .select_related('user', 'user__profile').order_by('created_at')):
        made[request.po_no] = request
    orders = (ErpPurchaseOrder.objects.filter(po_no__in=list(made), lines__open=True).distinct()
              .prefetch_related('lines').order_by('-po_date', '-po_no'))
    orders = list(orders)
    codes = {line.part_no for order in orders for line in order.lines.all()}
    names = dict(Part.objects.filter(part_no__in=codes).values_list('part_no', 'part_name'))
    vendors = dict(Vendor.objects.filter(erp_code__in=[o.vendor_code for o in orders if o.vendor_code]).values_list('erp_code', 'name'))
    result = []
    today = timezone.localdate()
    for order in orders:
        request = made[order.po_no]
        lines = []
        for line in sorted(order.lines.all(), key=lambda l: l.seq):
            lines.append({'seq': line.seq, 'part_no': line.part_no, 'name': names.get(line.part_no, ''),
                          'quantity': line.quantity, 'received': line.received, 'due_date': line.due_date,
                          'state': line_state(line), 'editable': line.valid and line.received <= 0})
        user = request.user
        who = ''
        if user:
            profile = getattr(user, 'profile', None)
            who = (profile.display_name if profile and profile.display_name else '') or user.get_full_name() or user.username
        waiting = [line['due_date'] for line in lines if line['due_date'] and line['state'] != '입고 끝']
        result.append({
            # 접혀 있을 때 머리줄에 보일 요약
            'total': sum(line['quantity'] for line in lines), 'next_due': min(waiting) if waiting else None,
            'late': sum(1 for due in waiting if due < today),
            'po_no': order.po_no, 'po_date': order.po_date, 'vendor': vendors.get(order.vendor_code) or request.vendor_name or order.vendor_code,
            'who': who, 'sent_at': request.created_at, 'lines': lines,
            'cancellable': bool(lines) and all(line['editable'] for line in lines), 'changes': [],
        })
    by_po = {order['po_no']: order for order in result}
    for change in _changes().filter(po_no__in=list(by_po)):        # 그 발주의 취소·수정 기록은 발주 안에 접어 둔다
        by_po[change.po_no]['changes'].append(change)
    return result


def _changes():
    return ErpPurchaseOrderChange.objects.exclude(status=ErpPurchaseOrderChange.SENDING).select_related('user', 'user__profile')


def recent_changes(limit=10, exclude=()):
    """목록에 없는 발주(통째 취소했거나 다 들어온 발주)의 최근 기록. 목록에 있는 발주의 기록은 그 발주 안에 보인다."""
    return list(_changes().exclude(po_no__in=list(exclude))[:limit])


def _live(order):
    """그때 ERP에서 다시 읽은 (발주서 머리, 줄들, 오류)."""
    day = order.po_date.strftime('%Y%m%d')
    ok, data, error = _call(HEADER_API, {'coCd': settings.ERP_COMPANY_CODE, 'poDtFrom': day, 'poDtTo': day})
    if not ok:
        return None, None, error or 'ERP 발주를 읽지 못했습니다'
    header = next((h for h in (data or {}).get('resultData') or [] if str(h.get('poNb') or '').strip() == order.po_no), None)
    if header is None:
        return None, None, 'ERP에 이 발주가 없습니다. 이미 지워졌을 수 있습니다'
    ok, data, error = _call(DETAIL_API, {'coCd': settings.ERP_COMPANY_CODE, 'poNb': order.po_no})
    if not ok:
        return None, None, error or 'ERP 발주 줄을 읽지 못했습니다'
    return header, (data or {}).get('resultData') or [], ''


def _blocked(row):
    if _number(row.get('rcvQt')) > 0:
        return '입고가 들어온 줄은 고칠 수 없습니다'
    if str(row.get('expireYn', '1')).strip() == '0':
        return '마감한 줄은 고칠 수 없습니다'
    return ''


def run(user, token, action, po_no, seq=None, quantity=None, due=None):
    """돌려주는 값: {'status': done|failed|half, 'message'}"""
    order = ErpPurchaseOrder.objects.filter(po_no=po_no).first()
    if order is None or not ErpPurchaseOrderRequest.objects.filter(po_no=po_no, status=ErpPurchaseOrderRequest.DONE).exists():
        return {'status': 'failed', 'message': '이 화면에서 등록한 발주가 아닙니다'}
    line = ErpPurchaseOrderLine.objects.filter(order=order, seq=seq).first() if seq else None
    if action != ErpPurchaseOrderChange.CANCEL and line is None:
        return {'status': 'failed', 'message': '그 줄을 찾지 못했습니다. 화면을 새로 고쳐 주세요'}
    before = {'quantity': line.quantity, 'due': line.due_date.isoformat() if line.due_date else ''} if line else {}
    after = {'quantity': quantity, 'due': due.isoformat()} if action == ErpPurchaseOrderChange.CHANGE else {}
    if after and before and float(before['quantity']) == quantity and before['due'] == after['due']:
        return {'status': 'failed', 'message': '바뀐 것이 없습니다'}
    try:
        with transaction.atomic():
            log = ErpPurchaseOrderChange.objects.create(token=token, user=user, action=action, po_no=po_no, seq=seq,
                                                        part_no=line.part_no if line else '', before=before, after=after)
    except IntegrityError:
        return {'status': 'failed', 'message': '이미 보낸 요청입니다. 화면을 새로 고쳐 확인해 주세요'}

    def finish(status, message=''):
        log.status, log.error = status, message[:300]
        log.save()
        logger.info('ERP 발주 %s %s %s-%s: %s %s', log.get_action_display(), status, po_no, seq or '', user, message)
        return {'status': status, 'message': message}

    header, rows, error = _live(order)
    if header is None:
        return finish(ErpPurchaseOrderChange.FAILED, error)
    company = settings.ERP_COMPANY_CODE

    if action == ErpPurchaseOrderChange.CANCEL:
        blocked = [f'{_seq(r)}번 줄: {_blocked(r)}' for r in rows if _blocked(r)]
        if blocked:
            return finish(ErpPurchaseOrderChange.FAILED, ' / '.join(blocked))
        ok, data, error = _call(DELETE_API, {'coCd': company, 'poNb': po_no})
        if not ok:
            return finish(ErpPurchaseOrderChange.HALF if data is None else ErpPurchaseOrderChange.FAILED, NO_REPLY if data is None else error)
        order.delete()
        return finish(ErpPurchaseOrderChange.DONE)

    row = next((r for r in rows if _seq(r) == seq), None)
    if row is None:
        return finish(ErpPurchaseOrderChange.FAILED, 'ERP 발주에 그 줄이 없습니다. 이미 지워졌을 수 있습니다')
    if _blocked(row):
        return finish(ErpPurchaseOrderChange.FAILED, _blocked(row))

    if action == ErpPurchaseOrderChange.REMOVE:
        if len(rows) == 1:
            return finish(ErpPurchaseOrderChange.FAILED, '줄이 하나뿐인 발주는 [발주 취소]로 지워 주세요')
        ok, data, error = _call(DELETE_LINE_API, {'coCd': company, 'poNb': po_no, 'poSq': seq})
        if not ok:
            return finish(ErpPurchaseOrderChange.HALF if data is None else ErpPurchaseOrderChange.FAILED, NO_REPLY if data is None else error)
        line.delete()
        ErpPurchaseOrder.objects.filter(pk=order.pk).update(erp_modified='')     # 다음에 ERP 발주를 받을 때 다시 읽게
        return finish(ErpPurchaseOrderChange.DONE)

    # 수량·납기 수정: 같은 단가로 새 줄을 더한 뒤 옛 줄을 지운다
    new_seq = max(_seq(r) for r in rows) + 1
    price = _number(row.get('poUm'))
    supply = round(quantity * price)
    vat = round(supply * VAT_RATE) if str(header.get('vatFg') or '0').strip() == '0' else 0
    day = due.strftime('%Y%m%d')
    body = {'coCd': company, 'keyNb': po_no, 'poSq': new_seq, 'itemCd': str(row.get('itemCd') or line.part_no).strip(),
            'dueDt': day, 'shipreqDt': day, 'poQt': quantity, 'poUm': price,
            'exchCd': str(row.get('exchCd') or header.get('exchCd') or 'KRW').strip(),
            'pogAm': supply, 'pogvAm1': vat, 'poghAm1': supply + vat, 'qcFg': str(row.get('qcFg') or '0').strip()}
    if str(row.get('umFg') or '').strip():
        body['umFg'] = str(row.get('umFg')).strip()
    ok, data, error = _call(ADD_LINE_API, body)
    if not ok:
        return finish(ErpPurchaseOrderChange.HALF if data is None else ErpPurchaseOrderChange.FAILED, NO_REPLY if data is None else error)
    ErpPurchaseOrderLine.objects.create(order=order, seq=new_seq, part_no=line.part_no, quantity=quantity, due_date=due, open=True)
    ErpPurchaseOrder.objects.filter(pk=order.pk).update(erp_modified='')
    ok, data, error = _call(DELETE_LINE_API, {'coCd': company, 'poNb': po_no, 'poSq': seq})
    if not ok:
        return finish(ErpPurchaseOrderChange.HALF,
                      f'새 줄({new_seq}번)은 들어갔는데 옛 줄({seq}번)을 지우지 못했습니다({error}). 옛 줄을 [줄 삭제]로 지워 주세요')
    line.delete()
    return finish(ErpPurchaseOrderChange.DONE)


@require_POST
@wms_permission_required('can_portal_planning')
def po_change(request):
    if not can_register(request.user):
        return JsonResponse({'error': '발주를 고칠 권한이 없습니다'}, status=403)
    try:
        body = json.loads(request.body or b'{}')
    except ValueError:
        body = {}
    action = str(body.get('action') or '')
    token = str(body.get('token') or '').strip()[:40]
    po_no = str(body.get('po_no') or '').strip()[:20]
    if action not in dict(ErpPurchaseOrderChange.ACTION_CHOICES) or not token or not po_no:
        return JsonResponse({'error': '요청이 올바르지 않습니다'}, status=400)
    try:
        seq = int(body.get('seq') or 0) or None
    except (TypeError, ValueError):
        seq = None
    quantity = due = None
    if action == ErpPurchaseOrderChange.CHANGE:
        today = timezone.localdate()
        try:
            quantity = float(body.get('quantity'))
        except (TypeError, ValueError):
            quantity = 0
        due = _day(str(body.get('due') or '').replace('-', ''))
        if quantity <= 0 or quantity != int(quantity) or due is None or due < today:
            return JsonResponse({'error': '수량은 1 이상의 정수, 납기일은 오늘 이후여야 합니다'}, status=400)
        quantity = int(quantity)
    return JsonResponse(run(request.user, token, action, po_no, seq, quantity, due))
