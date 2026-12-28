"""원재료 발주(업무포털 > 생산기획팀): 실제로 쓴 원재료 양과 현재 재고를 견줘 발주할 원재료를 가린다.

예전에는 성형팀 「원단위 중량 관리」의 [재고·발주] 탭이었다. 2026-12-16에 따로 떼어 메뉴로 만들었다.

- 사용량: ERP 생산출고 실적. ERP에서 받아 온 생산출고 기록(수불 구분 ISU_ERP) 중 원재료(품번 ZR…)를 달별로 더한다.
  예전에는 '생산 수량 × 성형 마스터 중량'으로 계산했는데, 마스터에 재료가 빠졌거나 중량이 틀리면 사용량도 틀렸다
  (2026-12-02 운영 비교: 합계는 1% 안쪽으로 같고, 품번에 따라 −30% ~ +9% 차이. 마스터에 없는 재료 3종은 아예 빠져 있었다)
- 3개월 평균: 선택한 달까지의 '끝난 달' 3개. 진행 중인 달은 덜 채워져 평균을 낮추므로 뺀다
- 재고: 원재료창고(3200)·3공장 창고(3000)·자재창고(2000)의 현재고 합계 (ERP 보정이 반영된 SCM 재고)
- 판정: 재고가 0 이하면 '재고 없음', 평균 한 달 사용량보다 적으면 '부족'.
  3개월 동안 쓴 적이 없는 원재료는 이 달 사용량을 기준으로 삼는다
- 원단위 중량 관리의 다른 탭(품번별·재질별 등)은 그대로 성형 마스터 중량으로 계산한다
- 발주 잔량: ERP에서 받아 둔 발주(erp_purchase_orders) 중 아직 덜 들어온 수량. 부족량을 발주 잔량이 채우면 '발주됨'으로 보고
  발주 필요에서 뺀다. 판정(재고 없음·부족·충분) 자체는 재고만으로 한다
- 사급·판매 품목: 거래처로 나간 출고(ERP 출고)는 사내 사용량에 넣지 않고, 화면 아래 묶음에 따로 보여 준다(build_supply_rows)
- 최근 입고: SCM에 받아 둔 입고 기록(ERP 입고·SCM 입고·수동 입고) 중 가장 늦은 날과 그날 들어온 양
"""
from datetime import datetime
from urllib.parse import quote

from django.db.models import Sum
from django.http import HttpResponse
from django.shortcuts import render
from django.utils import timezone

from orders.decorators import wms_permission_required
from . import erp_po_change, erp_po_register, erp_purchase_orders
from orders.models import Part
from .models import MaterialStock, MaterialTransaction, ResinType, Warehouse
from .quantities import stock_total
from .stock_reconciliation import SCM_ONLY_WAREHOUSE_CODES
from .resin_yield import _month_param, resin_of

STOCK_WAREHOUSES = ('3200', '3000', '2000')
AVERAGE_MONTHS = 3
ISSUE_TYPE = 'ISU_ERP'          # ERP 생산출고
MATERIAL_PREFIX = 'ZR'          # 원재료 품번
RECEIPT_TYPES = ('IN_ERP', 'IN_SCM', 'IN_MANUAL')   # ERP 입고, SCM 입고, 수동 입고
EMPTY, SHORT, ENOUGH = '재고 없음', '부족', '충분'
STATUS_ORDER = {EMPTY: 0, SHORT: 1, ENOUGH: 2}


def _previous(year, month):
    return (year - 1, 12) if month == 1 else (year, month - 1)


def _next(year, month):
    return (year + 1, 1) if month == 12 else (year, month + 1)


def average_months(year, month, today=None):
    """평균을 낼 달 (오래된 달부터): 선택한 달까지의 끝난 달 3개."""
    today = today or timezone.localdate()
    current = (year, month)
    while current >= (today.year, today.month):
        current = _previous(*current)
    months = [current]
    while len(months) < AVERAGE_MONTHS:
        months.append(_previous(*months[-1]))
    return months[::-1]


def issued_kg(year, month, kind=None):
    """그 달(한국 시각)에 ERP 생산출고로 나간 원재료별 양. {재료품번: kg}

    출고 기록은 수량이 음수이고, 출고 취소는 양수로 들어오므로 그대로 더해 부호만 뒤집는다.
    날짜는 범위로 비교한다 (date__month 같은 조건은 기록마다 변환이 일어나 느리다).
    """
    start = timezone.make_aware(datetime(year, month, 1))
    end = timezone.make_aware(datetime(*_next(year, month), 1))
    rows = (MaterialTransaction.objects
            .filter(transaction_type=kind or ISSUE_TYPE, date__gte=start, date__lt=end,
                    part__part_no__startswith=MATERIAL_PREFIX)
            .values('part__part_no').annotate(qty=Sum('quantity')))
    used = {}
    for row in rows:
        kg = round(-float(row['qty'] or 0), 4)
        if kg > 0:
            code = row['part__part_no'].strip().upper()
            used[code] = used.get(code, 0.0) + kg
    return used


def last_receipts(codes):
    """원재료별 가장 최근 입고. {재료품번: (날짜, 그날 들어온 kg)}"""
    found = {}
    rows = (MaterialTransaction.objects
            .filter(transaction_type__in=RECEIPT_TYPES, part__part_no__in=codes, quantity__gt=0)
            .values_list('part__part_no', 'date', 'quantity').order_by('-date'))
    for part_no, at, quantity in rows:
        code, day = part_no.strip().upper(), timezone.localtime(at).date()
        if code not in found:
            found[code] = [day, 0.0]
        if found[code][0] == day:
            found[code][1] += float(quantity)
    return {code: (day, round(kg, 4)) for code, (day, kg) in found.items()}


SUPPLY_TYPE = 'OUT_ERP'     # ERP 출고: 거래처로 나간 것 (사급·판매)
SUPPLY_MONTHS = 6           # 거래처 출고는 들쭉날쭉해서 여섯 달을 보고, 그중 몇 달 나갔는지를 같이 보여 준다


def build_supply_rows(year, month, today, in_house):
    """사급·판매 품목: 최근 여섯 달(끝난 달)이나 이 달에 거래처로 출고된 원재료. 화면의 같은 표에 그리려고 사내 품목과 같은 칸 이름을 쓴다.

    사내 사용과 거의 겹치지 않고 다음 달에도 나갈지 알 수 없어서 부족 판정은 하지 않는다(사용자 결정, 2026-12-16).
    재고는 SCM 전용 창고를 뺀 모든 창고를 더한다. 출고가 4200·9500 같은 다른 창고에서 나가기 때문이다.
    """
    current = (year, month)
    while current >= (today.year, today.month):
        current = _previous(*current)
    months = [current]
    while len(months) < SUPPLY_MONTHS:
        months.append(_previous(*months[-1]))
    months = months[::-1]
    shipped = {ym: issued_kg(*ym, kind=SUPPLY_TYPE) for ym in dict.fromkeys(months + [(year, month)])}
    codes = sorted({code for used in shipped.values() for code in used})
    parts = {p.part_no.strip().upper(): p for p in Part.objects.filter(part_no__in=codes).select_related('vendor')}
    resins = {code.strip().upper(): resin for code, resin in ResinType.objects.values_list('material_part_no', 'resin_type')}
    stocks = {}
    for row in (MaterialStock.objects.filter(part__part_no__in=codes).exclude(warehouse__code__in=SCM_ONLY_WAREHOUSE_CODES)
                .values('part__part_no', 'warehouse__code', 'warehouse__name').annotate(qty=Sum('quantity'))):
        kg = float(stock_total(row['qty']))
        if kg:
            stocks.setdefault(row['part__part_no'].strip().upper(), []).append({'code': row['warehouse__code'], 'name': row['warehouse__name'], 'kg': kg})
    orders = erp_purchase_orders.open_orders(codes, today)
    receipts = last_receipts(codes)
    rows = []
    for code in codes:
        monthly = [shipped[ym].get(code, 0.0) for ym in months]
        month_kg = shipped[(year, month)].get(code, 0.0)
        average = sum(monthly) / SUPPLY_MONTHS
        places = sorted(stocks.get(code, []), key=lambda p: p['code'])
        stock = sum(p['kg'] for p in places)
        part = parts.get(code)
        name = part.part_name if part else ''
        po_lines = orders.get(code, [])
        for po_line in po_lines:
            po_line['late'] = bool(po_line['due_date'] and po_line['due_date'] < today)
        po_open = round(sum(line['remaining'] for line in po_lines), 4)
        late = any(l['late'] for l in po_lines)
        receipt = receipts.get(code)
        full = (average or month_kg) * BAR_MONTHS
        bar_stock = round(min(max(stock, 0.0) / full, 1) * 100, 1) if full else (100.0 if stock > 0 else 0.0)
        rows.append({
            'material_part_no': code, 'material_name': name, 'resin': resin_of(code, name, '', resins),
            'vendor': part.vendor.name if part and part.vendor else '',
            'month_kg': month_kg, 'monthly': monthly, 'average_kg': average,
            'monthly_text': ' · '.join(f'{m}월 {kg:,.1f}kg' for (_, m), kg in zip(months, monthly)),
            'out_months': sum(kg > 0 for kg in monthly), 'shared': code in in_house,
            'by_warehouse': [], 'stock_places': places, 'stock_kg': stock,
            'cover_months': stock / average if average else None,
            'short_kg': 0.0, 'gap_kg': 0.0, 'status': ENOUGH, 'need': False, 'ordered': False,
            'section': 'supply', 'verdict': 'supply',
            'states': ' '.join(['supply'] + (['po'] if po_open > 0 else []) + (['late'] if late else [])),
            'po_open_kg': po_open, 'po_lines': po_lines,
            'po_qty_kg': round(sum(l['quantity'] for l in po_lines), 4), 'po_received_kg': round(sum(l['received'] for l in po_lines), 4),
            'po_due': next((l['due_date'] for l in po_lines if l['due_date']), None),
            'po_text': ' / '.join(f"{l['po_no']} {l['po_date']:%m-%d} 발주 {l['remaining']:,.0f}kg"
                                  + (f" (납기 {l['due_date']:%Y-%m-%d}{' 지남' if l['late'] else ''})" if l['due_date'] else '')
                                  for l in po_lines),
            'po_late_kg': round(sum(l['remaining'] for l in po_lines if l['late']), 4), 'po_late': late,
            'receipt_date': receipt[0] if receipt else None, 'receipt_kg': receipt[1] if receipt else None,
            'bar_stock': bar_stock,
            'bar_po': round(min((max(stock, 0.0) + po_open) / full, 1) * 100 - bar_stock, 1) if full else 0.0,
        })
    rows.sort(key=lambda r: (-r['out_months'], -r['average_kg'], r['material_part_no']))
    return rows


def build_order_report(year, month, today=None):
    today = today or timezone.localdate()
    months = average_months(year, month, today)
    usage = {ym: issued_kg(*ym) for ym in dict.fromkeys(months + [(year, month)])}  # usage[(년, 월)][재료품번] = kg

    codes = sorted({code for used in usage.values() for code in used})
    parts = {p.part_no.strip().upper(): p for p in Part.objects.filter(part_no__in=codes).select_related('vendor')}
    resins = {code.strip().upper(): resin for code, resin in ResinType.objects.values_list('material_part_no', 'resin_type')}
    stocks = {}
    for row in (MaterialStock.objects.filter(part__part_no__in=codes, warehouse__code__in=STOCK_WAREHOUSES)
                .values('part__part_no', 'warehouse__code').annotate(qty=Sum('quantity'))):
        stocks[row['part__part_no'], row['warehouse__code']] = float(stock_total(row['qty']))

    orders = erp_purchase_orders.open_orders(codes, today)
    receipts = last_receipts(codes)

    rows = []
    for code in codes:
        monthly = [usage[ym].get(code, 0.0) for ym in months]
        month_kg = usage[(year, month)].get(code, 0.0)
        average = sum(monthly) / AVERAGE_MONTHS
        basis = average or month_kg
        by_warehouse = [stocks.get((code, wh), 0.0) for wh in STOCK_WAREHOUSES]
        stock = sum(by_warehouse)
        status = EMPTY if stock <= 0 else SHORT if stock < basis else ENOUGH
        part = parts.get(code)
        name = part.part_name if part else ''
        short = max(basis - stock, 0.0)
        po_lines = orders.get(code, [])
        for po_line in po_lines:                                              # 납기가 지났는데 아직 덜 들어온 발주
            po_line['late'] = bool(po_line['due_date'] and po_line['due_date'] < today)
        po_open = round(sum(line['remaining'] for line in po_lines), 4)
        ordered = status != ENOUGH and po_open > 0 and po_open >= short       # 부족한 만큼은 이미 발주가 나가 있다
        receipt = receipts.get(code)
        rows.append({
            'material_part_no': code, 'material_name': name, 'resin': resin_of(code, name, '', resins),
            'vendor': part.vendor.name if part and part.vendor else '',
            'month_kg': month_kg, 'monthly': monthly, 'average_kg': average,
            'monthly_text': ' · '.join(f'{m}월 {kg:,.1f}kg' for (_, m), kg in zip(months, monthly)),
            'by_warehouse': by_warehouse, 'stock_kg': stock,
            'cover_months': stock / basis if basis else None,
            'short_kg': short,
            'status': status, 'need': status != ENOUGH and not ordered, 'ordered': ordered,
            'po_open_kg': po_open, 'po_lines': po_lines,
            'po_qty_kg': round(sum(l['quantity'] for l in po_lines), 4), 'po_received_kg': round(sum(l['received'] for l in po_lines), 4), 'po_due': next((l['due_date'] for l in po_lines if l['due_date']), None),
            'po_text': ' / '.join(f"{l['po_no']} {l['po_date']:%m-%d} 발주 {l['remaining']:,.0f}kg"
                                  + (f" (납기 {l['due_date']:%Y-%m-%d}{' 지남' if l['late'] else ''})" if l['due_date'] else '')
                                  for l in po_lines),
            'po_late_kg': round(sum(l['remaining'] for l in po_lines if l['late']), 4),
            'po_late': any(l['late'] for l in po_lines),
            'receipt_date': receipt[0] if receipt else None, 'receipt_kg': receipt[1] if receipt else None,
        })
    for r in rows:                                   # 화면·엑셀이 상태로 걸러 낼 때 쓰는 표시
        r['states'] = ' '.join(key for key, on in (
            ('need', r['need']), ('empty', r['status'] == EMPTY), ('short', r['status'] == SHORT),
            ('ordered', r['ordered']), ('po', r['po_open_kg'] > 0), ('late', r['po_late'])) if on)
        po = r['po_open_kg']                         # 화면 묶음: 발주해야 할 것 → 발주 나가 있는 것 → 충분한 것
        if r['need']:
            r['section'], r['verdict'] = 'todo', 'order' if not po else 'late_short' if r['po_late'] else 'more'
        elif po:
            r['section'], r['verdict'] = 'wait', 'late' if r['po_late'] else 'filled' if r['ordered'] else 'coming'
        else:
            r['section'], r['verdict'] = 'ok', 'fine'
        r['gap_kg'] = max(r['short_kg'] - po, 0.0)   # 발주해 둔 것이 다 들어와도 모자란 양
    rows.sort(key=lambda r: (SECTION_ORDER[r['section']], r['section'] == 'wait' and not r['po_late'], STATUS_ORDER[r['status']],
                             r['cover_months'] if r['cover_months'] is not None else 0, -r['average_kg']))
    names = dict(Warehouse.objects.filter(code__in=STOCK_WAREHOUSES).values_list('code', 'name'))
    for r in rows:                                   # 막대: 평균 한 달 사용량의 두 배를 끝으로 잡고 재고·발주 잔량이 어디까지 차는지
        basis, stock = r['average_kg'] or r['month_kg'], max(r['stock_kg'], 0.0)
        full = basis * BAR_MONTHS
        r['bar_stock'] = round(min(stock / full, 1) * 100, 1) if full else (100.0 if stock else 0.0)
        r['bar_po'] = round(min((stock + r['po_open_kg']) / full, 1) * 100 - r['bar_stock'], 1) if full else 0.0
        r['stock_places'] = [{'code': wh, 'name': names.get(wh, ''), 'kg': kg} for wh, kg in zip(STOCK_WAREHOUSES, r['by_warehouse'])]
    supply = build_supply_rows(year, month, today, {r['material_part_no'] for r in rows})
    shipping = {r['material_part_no'] for r in supply}
    for r in rows:
        r['ships'] = r['material_part_no'] in shipping        # 거래처로도 나가는 품목 (그 양은 사용량에 넣지 않았다)
    return {
        'rows': rows, 'supply_rows': supply, 'screen_rows': rows + supply, 'supply_months': SUPPLY_MONTHS,
        'months': [{'year': y, 'month': m, 'label': f'{m}월'} for y, m in months],
        'month_open': (year, month) >= (today.year, today.month),      # 선택한 달이 아직 진행 중 → '집계 중'
        'warehouses': [{'code': wh, 'name': names.get(wh, '')} for wh in STOCK_WAREHOUSES],
        'empty_count': sum(r['status'] == EMPTY for r in rows),
        'short_count': sum(r['status'] == SHORT for r in rows),
        'need_count': sum(r['need'] for r in rows),
        'ordered_count': sum(r['ordered'] for r in rows),
        'late_count': sum(r['po_late'] for r in rows),
        'po_count': sum(r['po_open_kg'] > 0 for r in rows),
        'po_kg': sum(r['po_open_kg'] for r in rows),
        'po_synced_at': erp_purchase_orders.last_synced(),
        'short_kg': sum(r['short_kg'] for r in rows if r['status'] != ENOUGH),
        'checked_at': timezone.localtime().strftime('%Y-%m-%d %H:%M'),
    }


SECTION_ORDER = {'todo': 0, 'wait': 1, 'ok': 2}
BAR_MONTHS = 2          # 막대 오른쪽 끝 = 평균 두 달 치

STATE_LABELS = {'need': '발주 필요', 'empty': '재고 없음', 'short': '부족', 'ordered': '발주됨', 'po': '발주 잔량 있음', 'late': '납기 지남'}
SORT_KEYS = {'code': 'material_part_no', 'name': 'material_name', 'resin': 'resin', 'vendor': 'vendor', 'month': 'month_kg',
             'avg': 'average_kg', 'stock': 'stock_kg', 'cover': 'cover_months', 'short': 'short_kg', 'po': 'po_open_kg',
             'receipt': 'receipt_date'}


def filter_rows(rows, params):
    """화면에서 고른 조건(검색어·업체·재질·상태·정렬)을 엑셀에도 똑같이 건다. (걸러진 행, 조건 설명)을 돌려준다."""
    words = (params.get('q') or '').lower().split()
    vendors, resins = ([name.strip() for name in (params.get(key) or '').split('|') if name.strip()] for key in ('vendor', 'resin'))
    state = params.get('state') or ''
    notes = []
    if words:
        rows = [r for r in rows if all(word in ' '.join((r['material_part_no'], r['material_name'], r['resin'], r['vendor'], r['po_text'])).lower()
                                       for word in words)]
        notes.append('검색 ' + ' '.join(words))
    if vendors:
        rows = [r for r in rows if (r['vendor'] or '업체 없음') in vendors]
        notes.append('업체 ' + ', '.join(vendors))
    if resins:
        rows = [r for r in rows if (r['resin'] or '미분류') in resins]
        notes.append('재질 ' + ', '.join(resins))
    if state in STATE_LABELS:
        rows = [r for r in rows if state in r['states'].split()]
        notes.append(STATE_LABELS[state])
    sort = params.get('sort') or ''
    key = SORT_KEYS.get(sort.rstrip('-'))
    if key:
        have = [r for r in rows if r[key] not in (None, '')]
        rows = sorted(have, key=lambda r: r[key], reverse=sort.endswith('-')) + [r for r in rows if r[key] in (None, '')]
    group = {'vendor': ('vendor', '업체 없음'), 'resin': ('resin', '미분류')}.get(params.get('group') or '')
    if group:                                          # 묶어 보기: 같은 업체·재질끼리 붙여 놓는다 (안에서는 위 순서 그대로)
        rows = sorted(rows, key=lambda r: r[group[0]] or group[1])
    return rows, ' · '.join(notes)


@wms_permission_required('can_portal_planning')
def resin_order(request):
    """원재료 발주 화면. SCM에 받아 둔 기록(생산출고·입고·ERP 발주)만 읽고 ERP는 부르지 않는다."""
    year, month = _month_param(request)
    sent_orders = erp_po_change.scm_orders()
    return render(request, 'material/resin_order.html', {
        'order': build_order_report(year, month), 'month': f'{year}-{month:02d}', 'mon': month,
        'can_register': erp_po_register.can_register(request.user), 'pack_kg': erp_po_register.PACK_KG,
        'sent_orders': sent_orders, 'po_changes': erp_po_change.recent_changes(exclude=[o['po_no'] for o in sent_orders]),
        'today': timezone.localdate(),
    })


@wms_permission_required('can_portal_planning')
def resin_order_excel(request):
    year, month = _month_param(request)
    order = build_order_report(year, month)
    order['rows'], order['filter_note'] = filter_rows(order['rows'], request.GET)
    response = HttpResponse(content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    filename = f'원재료 재고·발주 점검 ({year}년 {month}월).xlsx'
    response['Content-Disposition'] = f"attachment; filename*=UTF-8''{quote(filename)}"
    build_workbook(order, year, month).save(response)
    return response


def build_workbook(order, year, month):
    import openpyxl
    from openpyxl.styles import Font, PatternFill

    from .resin_yield_excel import FONT, KG, RED, _header, _page, _title, _widths, _write_row

    fill_empty = PatternFill('solid', start_color='FCE4E4', end_color='FCE4E4')
    fill_short = PatternFill('solid', start_color='FFF2CC', end_color='FFF2CC')
    month_labels = [m['label'] for m in order['months']]
    headers = (['발주', '상태', '재료품번', '재료명', '재질', '업체', f"{month}월 사용량(kg){' · 집계 중' if order['month_open'] else ''}"]
               + [f'{label} 사용량(kg)' for label in month_labels]
               + ['3개월 평균(kg)'] + [f"{w['code']} {w['name']}".strip() for w in order['warehouses']]
               + ['재고 합계(kg)', '재고 개월수', '부족량(kg)', '발주 잔량(kg)', '입고 예정일', '발주 내역', '최근 입고일', '최근 입고량(kg)'])
    number_cols = range(7, len(headers) + 1)
    formats = {col: KG for col in number_cols}
    months_col = len(headers) - 6
    formats[months_col] = '0.0;-0.0;"-"'
    for col in (len(headers) - 3, len(headers) - 2, len(headers) - 1):      # 입고 예정일·발주 내역·최근 입고일은 글자
        formats.pop(col, None)

    wb = openpyxl.Workbook()
    for title, rows in (('발주 필요', [r for r in order['rows'] if r['need']]), ('전체 원재료', order['rows'])):
        ws = wb.active if title == '발주 필요' else wb.create_sheet()
        ws.title = title
        _title(ws, len(headers), f'원재료 재고·발주 점검 - {title} ({year}년 {month}월)',
               f"사용량: ERP 생산출고 실적 · 평균: {'·'.join(month_labels)} · 재고: {order['checked_at']} 현재 "
               f"({', '.join(w['code'] for w in order['warehouses'])} 창고 합계) · 부족량 = 평균 한 달 사용량 − 재고"
               f" · 발주 잔량 = ERP 발주 중 아직 안 들어온 양, 부족량을 채우면 '발주됨'"
               + (f" · 조건: {order['filter_note']}" if order.get('filter_note') else ''))
        _header(ws, 3, headers)
        for i, r in enumerate(rows):
            row = 4 + i
            values = (['●' if r['need'] else '', r['status'] + (' · 발주됨' if r['ordered'] else ''), r['material_part_no'], r['material_name'], r['resin'],
                       r['vendor'], r['month_kg']] + r['monthly'] + [r['average_kg']] + r['by_warehouse']
                      + [r['stock_kg'], r['cover_months'] if r['cover_months'] is not None else '-', r['short_kg'],
                         r['po_open_kg'], (f"{r['po_due']:%Y-%m-%d}" + (' 지남' if r['po_late'] else '')) if r['po_due'] else '', r['po_text'],
                         f"{r['receipt_date']:%Y-%m-%d}" if r['receipt_date'] else '', r['receipt_kg'] if r['receipt_kg'] is not None else ''])
            fill = fill_empty if r['status'] == EMPTY else fill_short if r['status'] == SHORT else None
            values = [round(v, 2) if isinstance(v, float) else v for v in values]
            _write_row(ws, row, values, formats, fills={1: fill, 2: fill} if fill else None, stripe=i % 2 == 1)
            if r['need']:
                for col in (1, 2):
                    ws.cell(row, col).font = Font(name=FONT, size=10, bold=True,
                                                  color=RED if r['status'] == EMPTY else '9C5700')
        if not rows:
            ws.cell(4, 1, '해당 원재료 없음')
        _widths(ws, [6, 16, 14, 34, 9, 20] + [13] * (len(headers) - 11) + [13, 12, 48, 12, 13])
        ws.freeze_panes = 'D4'
        _page(ws)
    return wb
