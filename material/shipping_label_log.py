"""경신 박스 라벨의 발행내역: 이미 발행한 번호를 기억해서 같은 품번·LOT·시리얼이 두 번 나가지 않게 한다.

고객 요구사항: 같은 라벨(품번 + LOT + 시리얼)이 새 라벨로 또 발행되면 안 된다. 같은 라벨을 다시 찍는 재발행만 된다.
그래서 출하리스트가 시리얼을 매길 때 발행내역을 같이 본다 (`label_state`):

- 이 날보다 앞선 날에 발행한 번호는 이미 쓴 번호다. 납품 내역으로 계산한 번호보다 크면 그 다음부터 매긴다.
- 이 날보다 뒤의 날짜로 이미 발행한 번호와 겹치면 그 번호들을 건너뛴다.
- 이 날 발행한 번호는 그 줄의 것이다. 웹에서 발행한 라벨은 줄에 묶여 있어서, 나중에 납품 내역이 바뀌어도
  그 줄의 시리얼은 찍힌 번호 그대로 남는다. 엑셀로 찍은 것(줄에 안 묶임)은 번호가 맞는 줄이 '이미 발행됨'이 된다.

엑셀로 찍던 때의 내역은 라벨 프로그램 파일의 '발행내역' 시트를 올려서 넣는다 (`read_label_history`).
"""
from collections import defaultdict
from datetime import datetime

from django.db import transaction
from django.utils import timezone
from django.db.models import Count, Max

from .models import CustomerShipLabel

CUSTOMER = '경신'
HISTORY_SHEET = '발행내역'
HISTORY_HEADERS = ('발행일', '바코드', '품번', '품명', '수량', 'LOT NO', '시리얼번호')


class LabelState:
    """어느 날 출하리스트가 시리얼을 매길 때 필요한 발행내역. 열쇠는 (품번, LOT)."""

    def __init__(self):
        self.before = defaultdict(int)        # 앞선 날짜에 발행한 가장 큰 번호
        self.later = defaultdict(set)         # 뒤의 날짜로 이미 발행한 번호들
        self.free = defaultdict(set)          # 이 날 발행했지만 줄에 묶이지 않은 번호들 (엑셀 발행, 뺀 줄의 라벨)
        self.linked = defaultdict(list)       # 줄 번호 → 그 줄에 묶인 번호들 (웹 발행)

    def serials(self, row, boxes, used):
        """이 줄의 박스 시리얼들과 그중 이미 발행된 것. used = 이 품번·LOT으로 이미 쓴 마지막 번호.

        돌려주는 값: (시리얼 목록, 이미 발행된 번호 집합)
        """
        key = (row.part_no, row.lot_date)
        own = self.linked.get(row.pk)
        if own:
            return own, set(own)
        start = max(used, self.before.get(key, 0)) + 1
        later = self.later.get(key) or ()
        while True:                                                  # 뒤 날짜로 이미 발행한 번호와 겹치면 그 뒤로
            clash = [number for number in later if start <= number < start + boxes]
            if not clash:
                break
            start = max(clash) + 1
        serials = list(range(start, start + boxes))
        free = self.free.get(key) or set()
        issued = {number for number in serials if number in free}
        free -= issued                                               # 같은 번호를 다른 줄이 또 가져가지 못하게
        return serials, issued


def label_state(ship_date, rows):
    """그날 리스트의 줄들이 쓰는 품번·LOT의 발행내역을 읽는다."""
    state = LabelState()
    parts = {row.part_no for row in rows}
    if not parts:
        return state
    wanted = {(row.part_no, row.lot_date) for row in rows}
    row_ids = {row.pk for row in rows}
    labels = (CustomerShipLabel.objects.filter(customer=CUSTOMER, part_no__in=parts, voided_at__isnull=True)
              .values_list('part_no', 'lot_date', 'serial', 'ship_date', 'list_row_id'))
    for part_no, lot_date, serial, day, row_id in labels.iterator():
        key = (part_no, lot_date)
        if key not in wanted:
            continue
        if row_id in row_ids:
            state.linked[row_id].append(serial)
        elif day < ship_date:
            state.before[key] = max(state.before[key], serial)
        elif day > ship_date:
            state.later[key].add(serial)
        else:
            state.free[key].add(serial)
    for serials in state.linked.values():
        serials.sort()
    return state


def last_issued(pairs):
    """{(품번, LOT): 발행내역의 가장 큰 번호}. 입력 칸 아래의 '최종 시리얼' 안내에 쓴다."""
    parts = {part_no for part_no, _lot in pairs}
    if not parts:
        return {}
    found = (CustomerShipLabel.objects.filter(customer=CUSTOMER, part_no__in=parts, voided_at__isnull=True)
             .values_list('part_no', 'lot_date').annotate(last=Max('serial')).order_by())
    return {(part_no, lot_date): last for part_no, lot_date, last in found if (part_no, lot_date) in pairs}


def history_counts():
    """발행내역에 쌓인 라벨 수 {'total', 'excel', 'web', 'last_day', 'voided'}. 취소한 라벨은 voided에만 센다."""
    live = CustomerShipLabel.objects.filter(customer=CUSTOMER, voided_at__isnull=True)
    counts = dict(live.values_list('source').annotate(n=Count('id')))
    return {'total': sum(counts.values()), 'excel': counts.get('excel', 0), 'web': counts.get('web', 0),
            'last_day': live.aggregate(day=Max('ship_date'))['day'],
            'voided': CustomerShipLabel.objects.filter(customer=CUSTOMER, voided_at__isnull=False).count()}


def void_serials(part_no, lot_date, serials, user):
    """발행 취소: 그 번호의 라벨을 취소 표시한다. 기록은 남고, 번호는 다음 출하 때 다시 쓰인다. 돌려주는 값: 취소한 수"""
    if not serials:
        return 0
    return (CustomerShipLabel.objects
            .filter(customer=CUSTOMER, part_no=part_no, lot_date=lot_date, serial__in=list(serials),
                    voided_at__isnull=True)
            .update(voided_at=timezone.now(), voided_by=user if getattr(user, 'pk', None) else None))


def _lot_day(value):
    text = str(value).strip() if value is not None else ''
    if isinstance(value, float) and value.is_integer():
        text = str(int(value))
    try:
        return datetime.strptime(text, '%Y%m%d').date()
    except ValueError:
        return None


def read_label_history(workbook):
    """엑셀 라벨 프로그램의 '발행내역' 시트를 읽는다. 돌려주는 값: (라벨 목록, 읽지 못한 줄 수)

    라벨 = {'ship_date', 'part_no', 'lot_date', 'serial', 'quantity'}. 시트나 머리줄이 다르면 ValueError.
    """
    if HISTORY_SHEET not in workbook.sheetnames:
        raise ValueError(f"파일에 '{HISTORY_SHEET}' 시트가 없습니다. 경신 라벨 프로그램 파일을 올려 주세요.")
    rows = workbook[HISTORY_SHEET].iter_rows(values_only=True)
    head = next(rows, None) or ()
    if tuple(str(cell or '').strip() for cell in head[:7]) != HISTORY_HEADERS:
        raise ValueError(f"'{HISTORY_SHEET}' 시트의 첫 줄이 예상과 다릅니다 ({', '.join(HISTORY_HEADERS)} 순서여야 합니다).")
    labels, bad = [], 0
    for cells in rows:
        cells = tuple(cells[:7]) + (None,) * (7 - len(cells[:7]))
        day, _code, part_no, _name, quantity, lot, serial = cells
        if not part_no and not serial:
            continue
        lot_date = _lot_day(lot)
        ship_date = day.date() if isinstance(day, datetime) else day
        try:
            number = int(str(serial).strip())
            amount = int(float(str(quantity).replace(',', '').strip()))
        except (TypeError, ValueError):
            bad += 1
            continue
        if not part_no or not lot_date or not hasattr(ship_date, 'year') or number <= 0:
            bad += 1
            continue
        labels.append({'ship_date': ship_date, 'part_no': str(part_no).strip(), 'lot_date': lot_date,
                       'serial': number, 'quantity': amount})
    return labels, bad


@transaction.atomic
def save_label_history(labels, user):
    """읽은 엑셀 발행내역을 넣는다. 이미 있는 번호(품번·LOT·시리얼)는 건드리지 않는다. 돌려주는 값: (넣은 수, 이미 있던 수)

    웹에서 발행을 취소한 번호도 '이미 있는 번호'다: 같은 파일을 다시 올려도 취소한 라벨이 되살아나지 않는다."""
    have = set(CustomerShipLabel.objects.filter(customer=CUSTOMER).values_list('part_no', 'lot_date', 'serial'))
    fresh = []
    for label in labels:
        key = (label['part_no'], label['lot_date'], label['serial'])
        if key in have:
            continue
        have.add(key)
        fresh.append(CustomerShipLabel(customer=CUSTOMER, source='excel', issued_by=user, **label))
    CustomerShipLabel.objects.bulk_create(fresh, batch_size=500)
    return len(fresh), len(labels) - len(fresh)
