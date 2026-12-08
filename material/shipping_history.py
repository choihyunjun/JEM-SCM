"""경신출하관리의 출하 이력 조회: 어떤 품번의 어떤 LOT이 몇 번 시리얼로 언제(어느 송장으로) 나갔는지 찾는다.

출하 정보 탭은 품목별 '최종' 값만 보여 주므로, 지난 출하는 품번이나 날짜(기간)로 찾을 때만 여기서 펼친다.
근거는 올려 둔 납품 내역(송장)이다. 같은 날·같은 송장·같은 품번·같은 LOT의 줄은 한 건으로 묶는다.
시리얼은 저장된 값이 아니라 출하리스트와 같은 규칙으로 계산한다: 같은 품번·LOT으로 먼저 나간 수량을
지금 기준정보의 박스 포장수량으로 나눈 다음 번호부터 매긴다.
"""
import math
from collections import defaultdict

from django.db.models import Min, Q, Sum

from .customer_shipping import CUSTOMER, DESTINATIONS, _day
from .models import CustomerShipListRow, CustomerShipRecord

MAX_SHOWN = 500                 # 화면에 보여 줄 건수 (넘으면 최근 것부터 이만큼, 전부는 엑셀로)
HEADERS = ['송장일자', '진영 품번', '고객 품번', '품명', 'LOT', '수량', '박스 수', '시리얼(시작)', '시리얼(종료)',
           '송장번호', '도착처', '납품처']
WIDTHS = [12, 16, 16, 38, 12, 12, 9, 12, 12, 15, 18, 26]


def history_query(request):
    """주소에서 조회 조건을 읽는다. 품번도 날짜도 없으면 None (조회하지 않은 상태)."""
    part = (request.GET.get('hpart') or '').strip()[:50]
    first, last = _day(request.GET.get('hfrom')), _day(request.GET.get('hto'))
    if first and last and last < first:
        first, last = last, first
    if not (part or first or last):
        return None
    return {'part': part, 'first': first, 'last': last}


def _scope(items, part):
    """품번 조건에 맞는 납품 내역. 기준정보의 진영 품번·고객 품번과 똑같으면 그 품목, 아니면 일부만 맞아도 찾는다."""
    records = CustomerShipRecord.objects.filter(customer=CUSTOMER)
    if not part:
        return records
    word = part.upper()
    item = next((item for item in items if word in (item.part_no.upper(), item.customer_part_no.upper())), None)
    if item:
        return records.filter(part_no=item.part_no)
    return records.filter(Q(part_no__icontains=part) | Q(customer_part_no__icontains=part))


def shipping_history(items, query):
    """조회 조건에 맞는 출하 건들. 최근 것부터 돌려준다.

    돌려주는 값: {'lines': [...], 'count', 'total_quantity', 'lot_count', 'part_count'}
    한 건 = {'invoice_date', 'invoice_no', 'part_no', 'item', 'part_name', 'customer_part_no', 'lot_date',
             'quantity', 'boxes', 'serial_start', 'serial_end', 'ship_to'(도착처), 'destination'(송장의 납품처)}
    """
    by_part = {item.part_no: item for item in items}
    scope = _scope(items, query['part'])
    shipped = defaultdict(int)                          # (품번, LOT) → 조회 기간보다 먼저 나간 수량
    wanted = scope
    if query['first']:
        wanted = wanted.filter(invoice_date__gte=query['first'])
        earlier = (scope.filter(invoice_date__lt=query['first']).exclude(lot_date=None)
                   .values_list('part_no', 'lot_date').annotate(q=Sum('quantity')).order_by())
        for part_no, lot_date, quantity in earlier:
            shipped[(part_no, lot_date)] = quantity or 0
    if query['last']:
        wanted = wanted.filter(invoice_date__lte=query['last'])
    grouped = (wanted.values('invoice_date', 'invoice_no', 'part_no', 'lot_date')
               .annotate(q=Sum('quantity'), seq=Min('delivery_seq'), name=Min('part_name'),
                         customer_part=Min('customer_part_no'), place=Min('destination'))
               .order_by('invoice_date', 'invoice_no', 'seq', 'part_no'))
    lines = []
    for row in grouped:
        item = by_part.get(row['part_no'])
        line = {
            'invoice_date': row['invoice_date'], 'invoice_no': row['invoice_no'], 'part_no': row['part_no'],
            'item': item, 'part_name': (item.part_name if item else '') or row['name'] or '',
            'customer_part_no': (item.customer_part_no if item else row['customer_part']) or row['part_no'],
            'lot_date': row['lot_date'], 'quantity': row['q'] or 0, 'destination': row['place'] or '',
            'boxes': None, 'serial_start': None, 'serial_end': None,
        }
        if row['lot_date'] and item and item.box_qty:
            key = (row['part_no'], row['lot_date'])
            before = max(shipped[key], 0)
            line['boxes'] = math.ceil(line['quantity'] / item.box_qty)
            line['serial_start'] = math.ceil(before / item.box_qty) + 1
            line['serial_end'] = line['serial_start'] + line['boxes'] - 1
            shipped[key] += line['quantity']
        lines.append(line)
    _add_ship_to(lines)
    lines.reverse()
    return {
        'lines': lines, 'count': len(lines), 'total_quantity': sum(line['quantity'] for line in lines),
        'lot_count': len({(line['part_no'], line['lot_date']) for line in lines if line['lot_date']}),
        'part_count': len({line['part_no'] for line in lines}),
    }


def _add_ship_to(lines):
    """줄마다 'ship_to'(도착처: 사외창고·송도공장·베트남)를 붙인다. 그날 출하리스트의 같은 품번·LOT 줄에서 가져온다.

    출하리스트를 쓰기 전의 출하나 리스트에 없는 송장 줄은 빈 글자다. 한 품번·LOT이 그날 두 곳으로 나갔으면
    곳마다 수량을 같이 적는다.
    """
    if not lines:
        return
    days = {line['invoice_date'] for line in lines}
    rows = (CustomerShipListRow.objects
            .filter(customer=CUSTOMER, ship_date__gte=min(days), ship_date__lte=max(days),
                    part_no__in={line['part_no'] for line in lines})
            .values_list('ship_date', 'part_no', 'lot_date', 'destination').annotate(q=Sum('quantity')).order_by())
    found = defaultdict(dict)
    for ship_date, part_no, lot_date, destination, quantity in rows:
        found[(ship_date, part_no, lot_date)][destination] = quantity or 0
    for line in lines:
        places = found.get((line['invoice_date'], line['part_no'], line['lot_date']), {})
        names = [code for code in DESTINATIONS if code in places]            # 늘 같은 순서로
        if len(names) == 1:
            line['ship_to'] = DESTINATIONS[names[0]]
        else:
            line['ship_to'] = ' · '.join(f'{DESTINATIONS[code]} {places[code]:,}' for code in names)


def history_context(request, items):
    """출하 정보 탭에 얹을 값. 조회하지 않았으면 조건만 빈 채로 준다."""
    query = history_query(request)
    context = {'history_query': query or {'part': '', 'first': None, 'last': None}}
    if query:
        history = shipping_history(items, query)
        history['shown'] = history['lines'][:MAX_SHOWN]
        history['more'] = max(0, history['count'] - MAX_SHOWN)
        context['history'] = history
    return context


def history_sheet_rows(items, query):
    return [[line['invoice_date'], line['part_no'], line['customer_part_no'], line['part_name'], line['lot_date'],
             line['quantity'], line['boxes'], line['serial_start'], line['serial_end'], line['invoice_no'],
             line['ship_to'], line['destination']] for line in shipping_history(items, query)['lines']]
