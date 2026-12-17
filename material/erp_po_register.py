"""원재료 발주 화면에서 ERP(아마란스)에 발주서를 등록한다.

- 등록은 실제 ERP 자료를 만든다. API로 등록한 발주는 ERP 화면에서 고칠 수 없으므로(사용자 확인, 2026-12-16)
  단가까지 넣어 등록하고, 등록 전에 사람이 수량·납기·단가를 눈으로 확인한다.
- 단가·거래처·과세구분은 그 품목의 '직전 입고'를 ERP에서 그때그때 읽어 따라 쓴다(발주에는 단가가 비어 있는 일이 많고
  입고에는 늘 들어 있다). 직전 입고가 없으면 직전 발주를 따른다. SCM에는 단가를 저장하지 않는다.
- 1단계 범위: 직전 입고·발주가 원화(KRW)인 품목만. 따라 쓴 전표에 단가가 없으면 단가 0으로 등록한다.
  최근 발주가 없는 품목은 등록하는 사람이 거래처를 고르고 단가 0으로 등록한다(그 거래처의 최근 발주가 외화면 막는다).
  수입(외화) 발주는 ERP에서 등록한다.
- 한 번에 고른 품목은 거래처별로 발주서 하나씩 만든다.
- 같은 요청이 두 번 가지 않도록 요청 표(token)를 기록하고, ERP 응답이 끊기면 '확인 필요'로 남겨 다시 보내지 않게 한다.
"""
import json
import logging
import math
from datetime import date, timedelta

from django.conf import settings
from django.db import IntegrityError, transaction
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.http import require_POST

from orders.decorators import wms_permission_required
from orders.models import Part, Vendor
from .erp_purchase_orders import DETAIL_API, HEADER_API, MATERIAL_PREFIX, _day, _number
from .models import ErpPurchaseOrder, ErpPurchaseOrderLine, ErpPurchaseOrderRequest, MaterialTransaction

logger = logging.getLogger(__name__)

REGISTER_API = '/apiproxy/api20A02I00101'
RECEIPT_HEADER_API = '/apiproxy/api20A02S00201'      # 입고정보 헤더 (거래처·과세구분·환종)
RECEIPT_DETAIL_API = '/apiproxy/api20A02S00202'      # 입고정보 디테일 (입고 단가)
PACK_KG = 25                # 포장 단위. 기본 수량은 부족량을 이 단위로 올린다
DEFAULT_LEAD_DAYS = 14      # 직전 발주에서 납기 간격을 알 수 없을 때
VAT_RATE = 0.1
VAT_NAMES = {'0': '매입과세', '1': '수입영세', '2': '매입면세', '3': '매입기타'}


def _call(api, body):
    from .erp_api import call_erp_api
    return call_erp_api(api, body)


def can_register(user):
    """1단계에서는 관리자만 등록한다."""
    return bool(user.is_authenticated and user.is_superuser)


def pack(quantity):
    """포장 단위로 올린 수량 (최소 한 포장)."""
    return max(math.ceil(quantity / PACK_KG - 1e-9), 1) * PACK_KG


def _last_order(part_no):
    line = (ErpPurchaseOrderLine.objects.filter(part_no=part_no).select_related('order')
            .order_by('-order__po_date', '-order__po_no').first())
    return line.order if line else None


def _last_receipt(part_no):
    """SCM에 받아 둔 ERP 입고 기록 중 가장 최근 것: (ERP 입고번호, 입고순번, 입고일). 없으면 None."""
    row = (MaterialTransaction.objects.filter(part__part_no=part_no, erp_incoming_no__startswith='RV', quantity__gt=0)
           .order_by('-date', '-id').values_list('erp_incoming_no', 'date').first())
    if not row:
        return None
    number, _, seq = row[0].partition('-')
    return number, seq, timezone.localtime(row[1]).date()


def draft(part_nos, shortages=None, today=None, chosen=None):
    """고른 품목의 발주 초안. 거래처·단가·과세구분은 직전 '입고'를 ERP에서 읽어 따라 쓴다 (사용자 결정, 2026-12-16).

    직전 입고가 없으면 직전 발주를 따르고, 둘 다 없으면 사람이 거래처를 골라야 한다(chosen = {품번: ERP 거래처코드}).
    돌려주는 값: {'vendors': [{code, name, vat, vat_name, …, lines: [...]}], 'skipped': [{part_no, reason}],
                 'unassigned': [{part_no, name, shortage, suggest}], 'vendor_options': [{code, name}]}
    """
    today = today or timezone.localdate()
    shortages, chosen = shortages or {}, chosen or {}
    parts = {p.part_no: p for p in Part.objects.filter(part_no__in=part_nos).select_related('vendor', 'erp_main_vendor')}
    cache, vendors, skipped, unassigned = {}, {}, [], []

    def read(key, header_api, header_body, number_key, detail_api):      # ERP 전표의 (머리, 줄들). 못 읽으면 (None, None)
        if key not in cache:
            ok, data, error = _call(header_api, {'coCd': settings.ERP_COMPANY_CODE, **header_body})
            found = [h for h in ((data or {}).get('resultData') or []) if str(h.get(number_key) or '').strip() == key] if ok else []
            ok, data, error = _call(detail_api, {'coCd': settings.ERP_COMPANY_CODE, number_key: key})
            cache[key] = (found[0] if found else None, ((data or {}).get('resultData') or []) if ok else None)
        return cache[key]

    def read_order(order):
        day = order.po_date.strftime('%Y%m%d')
        return read(order.po_no, HEADER_API, {'poDtFrom': day, 'poDtTo': day}, 'poNb', DETAIL_API)

    def read_receipt(number, day):
        text = day.strftime('%Y%m%d')
        return read(number, RECEIPT_HEADER_API, {'rcvDtFrom': text, 'rcvDtTo': text}, 'rcvNb', RECEIPT_DETAIL_API)

    def group(code, header):                          # 거래처별 발주서. header가 없으면 국내 발주 기본값
        header = header or {}
        vat = str(header.get('vatFg') or '0').strip()
        vendor = vendors.setdefault(code, {
            'code': code, 'name': '', 'vat': vat, 'vat_name': VAT_NAMES.get(vat, vat),
            'po_fg': str(header.get('poFg') or '0').strip(), 'lc_yn': str(header.get('lcYn') or '0').strip(),
            'umvat_fg': str(header.get('umvatFg') or '0').strip(), 'lines': [],
        })
        return vendor if vendor['vat'] == vat else None

    def foreign(header):
        return str(header.get('exchCd') or 'KRW').strip().upper() != 'KRW'

    for part_no in dict.fromkeys(part_nos):
        part = parts.get(part_no)
        if not part_no.startswith(MATERIAL_PREFIX) or part is None:
            skipped.append({'part_no': part_no, 'reason': '원재료 품번이 아닙니다'})
            continue
        shortage = float(shortages.get(part_no) or 0)
        base = {'part_no': part_no, 'name': part.part_name, 'shortage': shortage, 'quantity': pack(shortage), 'chosen': False}
        last = _last_order(part_no)
        lead = DEFAULT_LEAD_DAYS                      # 납기 간격은 직전 발주의 발주일~납기일을 따른다
        header = line = None
        receipt = _last_receipt(part_no)
        if receipt:
            number, seq, day = receipt
            header, lines = read_receipt(number, day)
            if header is None or lines is None:
                skipped.append({'part_no': part_no, 'reason': f'ERP에서 직전 입고({number})를 읽지 못했습니다'})
                continue
            same = [l for l in lines if str(l.get('itemCd') or '').strip().upper() == part_no]
            line = next((l for l in same if str(l.get('rcvSq') or '').split('.')[0] == seq), same[0] if same else None)
            if line is not None:
                source = {'basis': '입고', 'last_date': day.isoformat(), 'last_quantity': _number(line.get('rcvQt')),
                          'price': max(_number(line.get('rcvUm')), 0)}
        if line is None and last is not None:
            header, lines = read_order(last)
            if header is None or lines is None:
                skipped.append({'part_no': part_no, 'reason': f'ERP에서 직전 발주({last.po_no})를 읽지 못했습니다'})
                continue
            line = next((l for l in lines if str(l.get('itemCd') or '').strip().upper() == part_no), None)
            if line is not None:
                source = {'basis': '발주', 'last_date': last.po_date.isoformat(), 'last_quantity': _number(line.get('poQt')),
                          'price': max(_number(line.get('poUm')), 0)}
        if line is None:                              # 따라 쓸 입고·발주가 없다: 사람이 고른 거래처로, 단가 0
            code = str(chosen.get(part_no) or '').strip()
            if not code:
                main = part.erp_main_vendor or part.vendor
                unassigned.append({**base, 'suggest': (main.erp_code or '') if main else ''})
                continue
            if not Vendor.objects.filter(erp_code=code).exists():
                skipped.append({'part_no': part_no, 'reason': '고른 거래처를 찾지 못했습니다'})
                continue
            recent = ErpPurchaseOrder.objects.filter(vendor_code=code).order_by('-po_date', '-po_no').first()
            header = read_order(recent)[0] if recent else None
            if recent and header is None:
                skipped.append({'part_no': part_no, 'reason': f'ERP에서 그 거래처의 최근 발주({recent.po_no})를 읽지 못했습니다'})
                continue
            if header and foreign(header):
                skipped.append({'part_no': part_no, 'reason': '고른 거래처는 수입(외화) 발주 거래처입니다'})
                continue
            source = {'basis': '', 'last_date': '', 'last_quantity': 0, 'price': 0}
            base['chosen'] = True
        else:
            code = str(header.get('trCd') or '').strip()
            if foreign(header):
                skipped.append({'part_no': part_no, 'reason': '수입(외화) 품목입니다'})
                continue
            if last is not None:
                due = ErpPurchaseOrderLine.objects.filter(order=last, part_no=part_no).values_list('due_date', flat=True).first()
                if due and (due - last.po_date).days > 0:
                    lead = (due - last.po_date).days
        vendor = group(code, header)
        if vendor is None:
            skipped.append({'part_no': part_no, 'reason': '같은 거래처의 다른 품목과 과세구분이 다릅니다'})
            continue
        vendor['lines'].append({**base, **source, 'due': (today + timedelta(days=lead)).isoformat(),
                                'price_type': str((line or {}).get('umFg') or '').strip()})

    found = dict(Vendor.objects.filter(erp_code__in=list(vendors)).values_list('erp_code', 'name'))
    result = [v for v in vendors.values() if v['lines']]
    for vendor in result:
        vendor['name'] = found.get(vendor['code']) or vendor['code']
    options = []
    if unassigned:
        options = [{'code': code, 'name': name} for code, name in
                   Vendor.objects.exclude(erp_code__isnull=True).exclude(erp_code='').order_by('name').values_list('erp_code', 'name')]
    return {'vendors': sorted(result, key=lambda v: v['name']), 'skipped': skipped, 'unassigned': unassigned, 'vendor_options': options}


def build_body(vendor, lines, today):
    """ERP 발주 등록 요청 본문. 금액은 수량 × 단가, 부가세는 매입과세일 때만 10%."""
    detail = []
    for seq, line in enumerate(lines, 1):
        supply = round(line['quantity'] * line['price'])
        vat = round(supply * VAT_RATE) if vendor['vat'] == '0' else 0
        due = line['due'].replace('-', '')
        row = {'poSq': seq, 'itemCd': line['part_no'], 'dueDt': due, 'shipreqDt': due, 'poQt': line['quantity'],
               'poUm': line['price'], 'exchCd': 'KRW', 'pogAm': supply, 'pogvAm1': vat, 'poghAm1': supply + vat, 'qcFg': '0'}
        if line.get('price_type'):
            row['umFg'] = line['price_type']
        detail.append(row)
    return {
        'coCd': settings.ERP_COMPANY_CODE, 'divCd': settings.ERP_DIVISION_CODE,
        'deptCd': settings.ERP_DEFAULT_DEPT_CODE, 'empCd': settings.ERP_DEFAULT_EMP_CODE,
        'keyFg': 'PO', 'keyDt': today.strftime('%Y%m%d'), 'trCd': vendor['code'], 'vatFg': vendor['vat'],
        'exchCd': 'KRW', 'exchRt': 1, 'poFg': vendor['po_fg'], 'lcYn': vendor['lc_yn'], 'umvatFg': vendor['umvat_fg'],
        'detail': detail,
    }


def submit(user, token, wanted, today=None):
    """발주를 ERP에 등록한다. wanted = {품번: {'quantity': 수량, 'due': 'YYYY-MM-DD'}}. 단가는 화면 값이 아니라 ERP 직전 발주에서 다시 읽는다.

    돌려주는 값: [{'vendor', 'status': done|failed|unknown|duplicate, 'po_no', 'message'}]
    """
    today = today or timezone.localdate()
    plan = draft(list(wanted), today=today, chosen={part_no: ask.get('vendor') for part_no, ask in wanted.items()})
    results = [{'vendor': s['part_no'], 'status': 'failed', 'po_no': '', 'message': s['reason']} for s in plan['skipped']]
    results += [{'vendor': u['part_no'], 'status': 'failed', 'po_no': '', 'message': '거래처를 고르지 않았습니다'} for u in plan['unassigned']]
    for vendor in plan['vendors']:
        lines = []
        for line in vendor['lines']:
            ask = wanted[line['part_no']]
            lines.append({**line, 'quantity': ask['quantity'], 'due': ask['due']})
        record = [{'part_no': l['part_no'], 'quantity': l['quantity'], 'due': l['due']} for l in lines]      # 단가는 남기지 않는다
        try:
            with transaction.atomic():
                log = ErpPurchaseOrderRequest.objects.create(
                    token=f'{token}:{vendor["code"]}', user=user, vendor_code=vendor['code'], vendor_name=vendor['name'], lines=record)
        except IntegrityError:
            results.append({'vendor': vendor['name'], 'status': 'duplicate', 'po_no': '', 'message': '이미 보낸 요청입니다. 화면을 새로 고쳐 확인해 주세요'})
            continue
        ok, data, error = _call(REGISTER_API, build_body(vendor, lines, today))
        po_no = str((data or {}).get('resultData') or '').strip() if ok else ''
        if ok and po_no:
            log.status, log.po_no = ErpPurchaseOrderRequest.DONE, po_no
            with transaction.atomic():                # 다음 ERP 발주 받기 전에도 화면에 바로 보이게 넣어 둔다
                order, _ = ErpPurchaseOrder.objects.get_or_create(po_no=po_no, defaults={'po_date': today, 'vendor_code': vendor['code']})
                order.lines.all().delete()
                ErpPurchaseOrderLine.objects.bulk_create([
                    ErpPurchaseOrderLine(order=order, seq=seq, part_no=l['part_no'], quantity=l['quantity'],
                                         due_date=_day(l['due'].replace('-', '')), open=True) for seq, l in enumerate(lines, 1)])
            message = ''
        elif data is None:                            # 응답을 못 받았다: ERP에 등록됐을 수도 있다
            log.status, log.error = ErpPurchaseOrderRequest.UNKNOWN, error or ''
            message = f'ERP 응답을 받지 못했습니다({error}). ERP에서 발주가 생겼는지 확인한 뒤에 다시 등록해 주세요'
        else:
            log.status, log.error = ErpPurchaseOrderRequest.FAILED, error or 'ERP가 발주번호를 주지 않았습니다'
            message = log.error
        log.save()
        logger.info('ERP 발주 등록 %s: %s %s %s', log.status, vendor['code'], po_no, user)
        results.append({'vendor': vendor['name'], 'status': log.status, 'po_no': po_no, 'message': message})
    return results


def _json(request):
    try:
        return json.loads(request.body or b'{}')
    except ValueError:
        return {}


@require_POST
@wms_permission_required('can_portal_planning')
def po_draft(request):
    if not can_register(request.user):
        return JsonResponse({'error': '발주 등록 권한이 없습니다'}, status=403)
    from .resin_order import ENOUGH, build_order_report
    body = _json(request)
    parts = [str(p).strip().upper() for p in (body.get('parts') or []) if str(p).strip()][:50]
    today = timezone.localdate()
    try:                                              # 화면에서 보고 있던 달의 부족량을 기본 수량으로 쓴다
        year, month = (int(x) for x in str(body.get('month') or '').split('-'))
        date(year, month, 1)
    except ValueError:
        year, month = today.year, today.month
    report = build_order_report(year, month)
    shortages = {r['material_part_no']: max(r['gap_kg'], 0) if r['status'] != ENOUGH else 0 for r in report['rows']}
    chosen = body.get('vendors') if isinstance(body.get('vendors'), dict) else {}
    return JsonResponse(draft(parts, shortages, today, {str(k).upper(): str(v) for k, v in chosen.items()}))


@require_POST
@wms_permission_required('can_portal_planning')
def po_submit(request):
    if not can_register(request.user):
        return JsonResponse({'error': '발주 등록 권한이 없습니다'}, status=403)
    body = _json(request)
    token = str(body.get('token') or '').strip()[:40]
    today = timezone.localdate()
    wanted = {}
    for line in body.get('lines') or []:
        part_no = str(line.get('part_no') or '').strip().upper()
        try:
            quantity = float(line.get('quantity'))
        except (TypeError, ValueError):
            quantity = 0
        due = _day(str(line.get('due') or '').replace('-', ''))
        if not part_no or quantity <= 0 or quantity != int(quantity) or due is None or due < today:
            return JsonResponse({'error': f'{part_no or "품번"}: 수량은 1 이상의 정수, 납기일은 오늘 이후여야 합니다'}, status=400)
        wanted[part_no] = {'quantity': int(quantity), 'due': due.isoformat(), 'vendor': str(line.get('vendor') or '').strip()[:20]}
    if not token or not wanted:
        return JsonResponse({'error': '등록할 품목이 없습니다'}, status=400)
    return JsonResponse({'results': submit(request.user, token, wanted, today)})
