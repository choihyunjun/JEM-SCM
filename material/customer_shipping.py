"""고객 출하 관리: 고객(경신) 포털의 납품 내역을 올려 두고 출하리스트·출하 정보·출하 현황을 계산해 보여 준다.

엑셀 'MASTER 파일'의 출하수량·출하정보(출하리스트 포함)·출하현황 시트를 대신한다. 조회·계산 전용이라 재고는 바꾸지 않는다.
계산 규칙(2026-12-07 사용자 확인):
  - 최종 LOT = 그 품번으로 출하한 제조 LOT 중 가장 늦은 날짜, 최종 시리얼 = 최종 LOT 출하 합계 ÷ 박스 포장수량
  - 초물 LOT(설변일이 있으면 그날 이후 첫 LOT)부터 LOT 3개까지 초물 표식을 붙인다
  - 출하리스트: 처음 나가는 LOT이면 "샘플제출 필요" + 시리얼 1번부터, 나간 적 있는 LOT이면 그 LOT의 다음 번호부터.
    더 늦은 LOT이 앞선 날짜에 이미 나갔으면 넣지 않는다 (선입선출. 처음에는 경고만 했다가 사용자 지시로 막음).
    줄은 넣은 순서대로 놓되, 같은 품번은 붙여서 LOT 순으로 놓는다 (뺐다가 다시 넣어도 제자리).
"""
import csv
import hashlib
import math
import re
import zipfile
from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from io import BytesIO, StringIO
from urllib.parse import quote

import openpyxl
from django.contrib import messages
from django.db import transaction
from django.db.models import Max, Sum
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST
from openpyxl.formatting.rule import CellIsRule
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.properties import PageSetupProperties

from orders.access import has_permission
from orders.decorators import wms_permission_required
from .models import (SHIP_DESTINATIONS, CustomerShipItem, CustomerShipListRow, CustomerShipPendingUpload,
                     CustomerShipRecord, CustomerShipUpload, MaterialTransaction)
from .quantities import human_quantity, input_quantity
from .shipping_label_log import label_state, last_issued

VIEW = 'can_wms_customer_ship_view'
EDIT = 'can_wms_customer_ship_edit'
CUSTOMER = '경신'
FIRST_ARTICLE_LOTS = 3          # 초물 LOT부터 이 개수의 LOT까지 초물 표식을 붙인다
TABS = ('list', 'backlog', 'info', 'status', 'overseas', 'items', 'uploads')
MAX_UPLOAD_BYTES = 30 * 1024 * 1024
PASTE_NAME = '붙여넣기'          # 붙여넣어 올린 자료가 올린 기록에 남는 이름
MAX_PASTE_CHARS = 2_000_000     # 이보다 많으면 파일로 올리게 한다
MAX_RANGE_DAYS = 92             # 출하 현황에서 날짜로 지정하는 기간의 최대 일수 (석 달, 날짜마다 한 칸이라 더 길면 표가 너무 넓다)
ERP_MATCH_DAYS = 7             # ERP 출고일이 송장일보다 이만큼 늦어도 같은 출하로 본다 (보통은 다음 영업일)
PENDING_GAP_ROWS = 30           # 확인 대기 카드에 보여 줄 차이 줄 수 (넘으면 "외 n곳")
DESTINATIONS = dict(SHIP_DESTINATIONS)          # 도착처 값 → 이름 (사외창고·송도공장·베트남)

# 포털 파일 머리글(공백 제거·소문자) → 저장 칸
HEADER_FIELDS = {
    '수주번호': 'order_no', '수주항번': 'order_line', '품번': 'customer_part_no', '품명': 'part_name',
    '업체품번': 'part_no', '검사방법': 'inspection', '납품수량': 'quantity', '제조lot': 'lot_no',
    '비고': 'remark', '전체비고': 'order_remark', 'box수량': 'box_qty', '봉지수량': 'pack_qty',
    '입하일자': 'arrival_date', '송장번호': 'invoice_no', 'deliveryseq': 'delivery_seq',
    '송장일자': 'invoice_date', '공급업체': 'destination',
}
REQUIRED_FIELDS = ('part_no', 'quantity', 'lot_no', 'invoice_no', 'invoice_date')


# ---------------------------------------------------------------------------
# 값 정리
# ---------------------------------------------------------------------------
def _norm(value):
    return re.sub(r'\s+', '', str(value if value is not None else '')).lower()


def _text(value, limit=200):
    if value is None:
        return ''
    if isinstance(value, float) and value == int(value):
        value = int(value)
    return str(value).strip()[:limit]


def _int(value):
    if value is None or value == '' or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return int(value)
    try:
        return int(Decimal(str(value).replace(',', '').strip()))
    except (InvalidOperation, ValueError):
        return None


def _day(value):
    """yyyymmdd(글자·숫자), yyyy-mm-dd, 엑셀 날짜 칸을 날짜로 바꾼다. 못 바꾸면 None."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    digits = re.sub(r'\D', '', _text(value))
    if len(digits) != 8:
        return None
    try:
        return date(int(digits[:4]), int(digits[4:6]), int(digits[6:]))
    except ValueError:
        return None


def _whole(value):
    """사람이 넣은 수량: 1 이상의 정수만 받는다. 빈 칸·소수·0·음수는 None."""
    try:
        return int(human_quantity(input_quantity(value)))
    except ValueError:
        return None


def _padded(value, width):
    """'10'과 '00010'처럼 파일마다 0 채움이 달라도 같은 값으로 본다."""
    text = _text(value, 30)
    return text.zfill(width) if text.isdigit() else text


def _row_key(row):
    """같은 줄인지 판단하는 값. 송장번호+순번만으로는 부족해서(같은 순번에 수량이 다른 줄이 실제로 있다)
    수주·품번·LOT·수량까지 같아야 같은 줄로 본다."""
    raw = '|'.join([CUSTOMER, row['invoice_no'], row['delivery_seq'], row['order_no'], row['order_line'],
                    row['part_no'], row['lot_no'], str(row['quantity'])])
    return hashlib.sha1(raw.encode('utf-8')).hexdigest()


# ---------------------------------------------------------------------------
# 파일 읽기
# ---------------------------------------------------------------------------
def _find_table(workbook):
    """납품 내역 표가 있는 시트, 머리글 줄 번호, 열 위치를 찾는다. MASTER 파일이면 '출하수량' 시트를 먼저 본다."""
    names = workbook.sheetnames
    ordered = [n for n in names if n == '출하수량'] + [n for n in names if n != '출하수량']
    for name in ordered:
        sheet = workbook[name]
        for row_no, row in enumerate(sheet.iter_rows(min_row=1, max_row=15, values_only=True), 1):
            columns = {}
            for index, cell in enumerate(row):
                field = HEADER_FIELDS.get(_norm(cell))
                if field and field not in columns:      # 같은 머리글이 두 번이면 앞의 것(원자료)을 쓴다
                    columns[field] = index
            if all(field in columns for field in REQUIRED_FIELDS):
                return sheet, row_no, columns
    return None, None, None


def read_delivery_rows(workbook):
    """납품 내역 줄을 읽는다. (시트 이름, 줄 목록, 읽지 못한 줄 번호 목록)"""
    sheet, header_row, columns = _find_table(workbook)
    if sheet is None:
        raise ValueError('납품 내역 표를 찾지 못했습니다. 업체품번·납품수량·제조 LOT·송장번호·송장일자 머리글이 있는 '
                         '파일인지 확인해 주세요.')
    rows, problems = [], []
    for row_no, row in enumerate(sheet.iter_rows(min_row=header_row + 1, values_only=True), header_row + 1):
        def cell(field):
            index = columns.get(field)
            return row[index] if index is not None and index < len(row) else None

        part_no, invoice_no = _text(cell('part_no'), 50), _text(cell('invoice_no'), 30)
        if not part_no and not invoice_no:
            continue                                    # 빈 줄 (수식만 걸린 줄 포함)
        quantity, invoice_date = _int(cell('quantity')), _day(cell('invoice_date'))
        if not part_no or not invoice_no or quantity is None or invoice_date is None:
            problems.append(row_no)
            continue
        data = {
            'order_no': _text(cell('order_no'), 30),
            'order_line': _padded(cell('order_line'), 5),
            'customer_part_no': _text(cell('customer_part_no'), 50),
            'part_no': part_no,
            'part_name': _text(cell('part_name'), 200),
            'inspection': _text(cell('inspection'), 20),
            'quantity': quantity,
            'lot_no': _text(cell('lot_no'), 20),
            'lot_date': _day(cell('lot_no')),
            'box_qty': _int(cell('box_qty')),
            'pack_qty': _int(cell('pack_qty')),
            'remark': _text(cell('remark'), 200),
            'order_remark': _text(cell('order_remark'), 200),
            'arrival_date': _day(cell('arrival_date')),
            'invoice_no': invoice_no,
            'delivery_seq': _padded(cell('delivery_seq'), 6),
            'invoice_date': invoice_date,
            'destination': _text(cell('destination'), 100),
        }
        data['row_key'] = _row_key(data)
        rows.append(data)
    return sheet.title, rows, problems


def read_master_items(workbook):
    """MASTER 파일의 '출하정보' 시트 왼쪽 표(품번·부품품번·포장 사양)를 읽는다. 그 시트가 없으면 빈 목록."""
    name = next((n for n in workbook.sheetnames if n.replace(' ', '').startswith('출하정보')), None)
    if not name:
        return []
    sheet = workbook[name]
    header_row, columns = None, {}
    for row_no, row in enumerate(sheet.iter_rows(min_row=1, max_row=10, max_col=12, values_only=True), 1):
        labels = {}
        for index, cell in enumerate(row):
            labels.setdefault(_norm(cell), index)
        if '품번' in labels and '부품품번' in labels:
            header_row, columns = row_no, labels
            break
    if header_row is None:
        return []

    def column(prefix):
        return next((i for label, i in columns.items() if label.startswith(prefix)), None)

    at = {key: column(prefix) for key, prefix in (
        ('customer_part_no', '품번'), ('part_no', '부품품번'), ('part_name', '품명'), ('box_qty', '박스포장수량'),
        ('pack_qty', '소포장수량'), ('max_stack', 'box최대적재단수'), ('box_type', '박스종류'),
        ('mass_production', '양산일정'))}
    at['customer_part_no'] = columns['품번']
    items = []
    for row in sheet.iter_rows(min_row=header_row + 1, max_col=12, values_only=True):
        def cell(key):
            index = at.get(key)
            return row[index] if index is not None and index < len(row) else None

        part_no = _text(cell('part_no'), 50)
        if not part_no:
            continue
        schedule = cell('mass_production')
        items.append({
            'customer_part_no': _text(cell('customer_part_no'), 50) or part_no,
            'part_no': part_no,
            'part_name': _text(cell('part_name'), 200),
            'box_qty': max(_int(cell('box_qty')) or 0, 0),
            'pack_qty': max(_int(cell('pack_qty')) or 0, 0),
            'max_stack': max(_int(cell('max_stack')) or 0, 0),
            'box_type': _text(cell('box_type'), 30),
            'mass_production': schedule.strftime('%Y-%m-%d') if isinstance(schedule, (date, datetime))
            else _text(schedule, 30),
        })
    return items


class _PastedSheet:
    """붙여넣은 표를 엑셀 시트처럼 읽게 해 주는 껍데기 (read_delivery_rows가 쓰는 만큼만 흉내 낸다)."""
    title = PASTE_NAME

    def __init__(self, rows):
        self.rows = rows

    def iter_rows(self, min_row=1, max_row=None, **_):
        return iter(self.rows[min_row - 1:max_row])


class _PastedBook:
    def __init__(self, rows):
        self.sheet = _PastedSheet(rows)
        self.sheetnames = [PASTE_NAME]

    def __getitem__(self, name):
        return self.sheet

    def close(self):
        pass


def read_pasted_table(text):
    """엑셀에서 복사해 붙여넣은 글자(칸은 탭, 줄은 줄바꿈)를 엑셀 파일처럼 읽을 수 있는 표로 바꾼다.

    칸 안에 줄바꿈이 있으면 엑셀이 그 칸을 따옴표로 묶어 보내므로, csv 방식으로 풀어야 줄이 어긋나지 않는다.
    숫자는 화면에 보이는 모양("105,000")으로 오는데, 쉼표와 앞뒤 공백은 _int가 걷어 낸다.
    """
    try:
        rows = [tuple(row) for row in csv.reader(StringIO(text.replace('\x00', ''), newline=''), delimiter='\t')]
    except csv.Error:
        raise ValueError('붙여넣은 내용을 읽지 못했습니다. 엑셀에서 머리글 줄부터 다시 복사해 붙여넣어 주세요.')
    if any(re.fullmatch(r'#{2,}', cell.strip()) for row in rows for cell in row):
        # 칸이 좁으면 엑셀이 숫자·날짜를 ####로 보여 주고, 복사해도 그대로 온다
        raise ValueError('붙여넣은 내용에 ####로 보이는 칸이 있습니다. 엑셀에서 칸 너비를 넓혀 값이 다 보이게 한 뒤 '
                         '다시 복사해 주세요.')
    return _PastedBook(rows)


# ---------------------------------------------------------------------------
# 저장
# ---------------------------------------------------------------------------
def new_delivery_rows(rows):
    """이미 들어 있는 줄(같은 row_key)과 파일 안에서 겹치는 줄을 뺀, 새로 들어갈 줄."""
    keys = [row['row_key'] for row in rows]
    seen = set()
    for start in range(0, len(keys), 500):
        seen.update(CustomerShipRecord.objects.filter(row_key__in=keys[start:start + 500])
                    .values_list('row_key', flat=True))
    fresh = []
    for row in rows:
        if row['row_key'] in seen:
            continue
        seen.add(row['row_key'])
        fresh.append(row)
    return fresh


@transaction.atomic
def save_delivery_rows(rows, file_name, user):
    """이미 있는 줄(같은 row_key)은 빼고 새 줄만 넣는다. 올린 기록을 돌려준다."""
    fresh = new_delivery_rows(rows)
    upload = CustomerShipUpload.objects.create(customer=CUSTOMER, file_name=file_name[:200], uploaded_by=user,
                                               total_rows=len(rows))
    CustomerShipRecord.objects.bulk_create(
        [CustomerShipRecord(upload=upload, customer=CUSTOMER, **row) for row in fresh], batch_size=500)
    dates = [row['invoice_date'] for row in rows]
    upload.new_rows = len(fresh)
    upload.duplicate_rows = len(rows) - len(fresh)
    upload.first_invoice_date = min(dates) if dates else None
    upload.last_invoice_date = max(dates) if dates else None
    upload.save()
    return upload


@transaction.atomic
def add_missing_items(items, user):
    """기준정보에 없는 품번만 새로 만든다 (이미 있는 품목은 손대지 않는다)."""
    have = set(CustomerShipItem.objects.filter(customer=CUSTOMER).values_list('part_no', flat=True))
    order = (CustomerShipItem.objects.filter(customer=CUSTOMER).aggregate(m=Max('sort_order'))['m'] or 0)
    made = 0
    for data in items:
        if data['part_no'] in have:
            continue
        have.add(data['part_no'])
        order += 10
        CustomerShipItem.objects.create(customer=CUSTOMER, sort_order=order, updated_by=user, **data)
        made += 1
    return made


# ---------------------------------------------------------------------------
# 넣기 전 대조 (엑셀에서 '검증' 시트로 먼저 확인한 뒤 '출하수량'에 붙이던 순서)
# ---------------------------------------------------------------------------
ROW_DATE_FIELDS = ('lot_date', 'arrival_date', 'invoice_date')


def upload_gaps(fresh):
    """새로 들어갈 줄을 넣었을 때 출하리스트와 어긋나는 곳. 출하리스트가 있는 송장일자만 본다.

    그날 이미 들어 있는 납품 내역에 새 줄을 더한 합계를 품번+LOT 묶음으로 리스트와 비교한다 (_invoice_check와 같은 기준).
    돌려주는 값: [{'ship_date', 'part_no', 'lot_date', 'listed', 'invoiced', 'state'}]
    state: differ(수량 다름), missing(송장에 없음), extra(출하리스트에 없음)
    """
    days = {row['invoice_date'] for row in fresh}
    if not days:
        return []
    listed = defaultdict(lambda: defaultdict(int))
    planned = CustomerShipListRow.objects.filter(customer=CUSTOMER, ship_date__gte=min(days), ship_date__lte=max(days))
    for ship_date, part_no, lot_date, quantity in planned.values_list('ship_date', 'part_no', 'lot_date', 'quantity'):
        if ship_date in days:
            listed[ship_date][(part_no, lot_date)] += quantity
    gaps = []
    for day in sorted(listed):
        invoiced = defaultdict(int)
        stored = (CustomerShipRecord.objects.filter(customer=CUSTOMER, invoice_date=day)
                  .values_list('part_no', 'lot_date').annotate(q=Sum('quantity')).order_by())
        for part_no, lot_date, quantity in stored:
            invoiced[(part_no, lot_date)] += quantity or 0
        for row in fresh:
            if row['invoice_date'] == day:
                invoiced[(row['part_no'], row['lot_date'])] += row['quantity']
        for key in sorted(set(listed[day]) | set(invoiced), key=lambda k: (k[0], k[1] or date.min)):
            want, got = listed[day].get(key), invoiced.get(key)
            if want == got:
                continue
            state = 'missing' if got is None else 'extra' if want is None else 'differ'
            gaps.append({'ship_date': day, 'part_no': key[0], 'lot_date': key[1], 'listed': want, 'invoiced': got,
                         'state': state})
    return gaps


def _pending():
    return CustomerShipPendingUpload.objects.filter(customer=CUSTOMER).select_related('uploaded_by').first()


def _pending_rows(pending):
    """확인 대기 칸(JSON)에 글자로 둔 날짜를 날짜로 되돌린다."""
    return [{key: date.fromisoformat(value) if key in ROW_DATE_FIELDS and value else value
             for key, value in row.items()} for row in pending.rows]


@transaction.atomic
def hold_upload(rows, fresh, items, file_name, user):
    """출하리스트와 달라서 바로 넣지 않는 파일을 확인 대기로 둔다. 새 줄만 보관한다."""
    dates = [row['invoice_date'] for row in rows]
    packed = [{key: value.isoformat() if isinstance(value, date) else value for key, value in row.items()}
              for row in fresh]
    return CustomerShipPendingUpload.objects.create(
        customer=CUSTOMER, file_name=file_name[:200], uploaded_by=user, total_rows=len(rows),
        first_invoice_date=min(dates), last_invoice_date=max(dates), rows=packed, items=items)


@transaction.atomic
def confirm_pending(pending, user):
    """확인 대기 파일을 납품 내역에 넣는다. 돌려주는 값: (올린 기록, 새로 만든 품목 수)"""
    upload = save_delivery_rows(_pending_rows(pending), pending.file_name, user)
    upload.total_rows = pending.total_rows                      # 올린 기록에는 파일 전체 기준으로 남긴다
    upload.duplicate_rows = pending.total_rows - upload.new_rows
    upload.first_invoice_date = pending.first_invoice_date
    upload.last_invoice_date = pending.last_invoice_date
    upload.save()
    made_items = add_missing_items(pending.items, user) if pending.items else 0
    pending.delete()
    return upload, made_items


def pending_state(pending):
    """확인 대기 카드에 보여 줄 내용. 출하리스트를 고치면 다시 계산되도록 저장하지 않고 볼 때마다 대조한다."""
    fresh = new_delivery_rows(_pending_rows(pending))
    gaps = upload_gaps(fresh)
    return {
        'upload': pending, 'new_count': len(fresh), 'gaps': gaps[:PENDING_GAP_ROWS],
        'gap_count': len(gaps), 'hidden_gaps': max(len(gaps) - PENDING_GAP_ROWS, 0),
        'days': {row['invoice_date'] for row in fresh},
    }


# ---------------------------------------------------------------------------
# 계산
# ---------------------------------------------------------------------------
def boxes_used(records, by_part):
    """납품 내역에서 품번별 {LOT: 이미 쓴 박스 수(= 마지막 시리얼)}.

    같은 날·같은 송장·같은 품번·같은 LOT의 줄은 한 번의 출하로 묶고, 출하마다 박스 수를 올림해서 더한다.
    누적 수량을 한꺼번에 나누면 덜 찬 박스가 두 번 나간 LOT에서 번호가 겹친다 (900 + 900 → 1박스로 잘못 센다).
    """
    used = defaultdict(lambda: defaultdict(int))
    grouped = (records.exclude(lot_date=None).values_list('part_no', 'lot_date', 'invoice_date', 'invoice_no')
               .annotate(q=Sum('quantity')).order_by())
    for part_no, lot_date, _invoice_date, _invoice_no, quantity in grouped:
        item = by_part.get(part_no)
        if item and item.box_qty and (quantity or 0) > 0:
            used[part_no][lot_date] += math.ceil(quantity / item.box_qty)
    return used


def shipping_summary(items):
    """품목별 누적 출하·최종 LOT·최종 시리얼·초물 표식 남은 횟수. 엑셀 '출하정보' 시트와 같은 규칙."""
    used = boxes_used(CustomerShipRecord.objects.filter(customer=CUSTOMER), {item.part_no: item for item in items})
    by_part = defaultdict(lambda: {'total': 0, 'lots': defaultdict(int), 'last_invoice': None})
    grouped = (CustomerShipRecord.objects.filter(customer=CUSTOMER)
               .values_list('part_no', 'lot_date').annotate(q=Sum('quantity'), d=Max('invoice_date')).order_by())
    for part_no, lot_date, quantity, last_invoice in grouped:
        entry = by_part[part_no]
        entry['total'] += quantity or 0
        if lot_date:
            entry['lots'][lot_date] += quantity or 0
        if last_invoice and (entry['last_invoice'] is None or last_invoice > entry['last_invoice']):
            entry['last_invoice'] = last_invoice
    rows = []
    for item in items:
        entry = by_part.get(item.part_no)
        row = {'item': item, 'total': 0, 'last_lot': None, 'last_lot_qty': 0, 'last_serial': None,
               'last_invoice': None, 'first_lot': None, 'lots_since': 0, 'tag_left': 0, 'state': 'none'}
        lots = entry['lots'] if entry else {}
        if entry:
            row['total'], row['last_invoice'] = entry['total'], entry['last_invoice']
        if lots:
            row['last_lot'] = max(lots)
            row['last_lot_qty'] = lots[row['last_lot']]
            if item.box_qty:
                row['last_serial'] = used[item.part_no][row['last_lot']]
            since = sorted(lot for lot in lots if not item.design_change_date or lot >= item.design_change_date)
            if since:
                row['first_lot'], row['lots_since'] = since[0], len(since)
                row['tag_left'] = max(0, FIRST_ARTICLE_LOTS - len(since))
                row['state'] = 'tag' if row['tag_left'] else 'done'
            else:                                       # 설변일 이후 출하가 아직 없다 → 다음 출하가 초물
                row['tag_left'], row['state'] = FIRST_ARTICLE_LOTS, 'changed'
        else:
            row['tag_left'] = FIRST_ARTICLE_LOTS         # 출하 이력 없음 → 첫 출하가 초물
        rows.append(row)
    known = {item.part_no for item in items}
    unknown = sorted(part_no for part_no in by_part if part_no not in known)
    return rows, unknown


def _lots_before(ship_date, by_part):
    """그날 출하리스트 계산의 출발점: 품번별 {LOT: 이미 나간 수량}과 {LOT: 이미 쓴 박스 수}.

    그날보다 앞선 송장일자의 납품 내역에, 납품 내역이 아직 올라오지 않은 앞 날짜의 출하리스트를 더한다
    (어제 출하분을 아직 안 올렸어도 어제 출하리스트가 있으면 시리얼이 이어진다).
    박스 수는 출하(송장 묶음·리스트 줄)마다 올림해서 더한다.
    돌려주는 값: (품번별 LOT 수량, 품번별 LOT 박스 수, 납품 내역이 올라와 있는 마지막 송장일, 대신 더한 출하리스트 날짜들)
    """
    records = CustomerShipRecord.objects.filter(customer=CUSTOMER, invoice_date__lt=ship_date)
    covered = records.aggregate(d=Max('invoice_date'))['d']
    lots = defaultdict(lambda: defaultdict(int))
    grouped = (records.exclude(lot_date=None).values_list('part_no', 'lot_date')
               .annotate(q=Sum('quantity')).order_by())
    for part_no, lot_date, quantity in grouped:
        lots[part_no][lot_date] += quantity or 0
    used = boxes_used(records, by_part)
    earlier = CustomerShipListRow.objects.filter(customer=CUSTOMER, ship_date__lt=ship_date)
    if covered:
        earlier = earlier.filter(ship_date__gt=covered)
    carried = set()
    for row in earlier:
        lots[row.part_no][row.lot_date] += row.quantity
        item = by_part.get(row.part_no)
        if item and item.box_qty:
            used[row.part_no][row.lot_date] += math.ceil(row.quantity / item.box_qty)
        carried.add(row.ship_date)
    return lots, used, covered, sorted(carried)


def _list_line(row, item, lots, used=0):
    """출하리스트 한 줄 계산. lots = 이 품번으로 이 줄보다 먼저 나간 {LOT: 수량}, used = 이 LOT으로 이미 쓴 박스 수."""
    box_qty = item.box_qty if item else 0
    later = [lot for lot in lots if lot > row.lot_date]
    line = {
        'row': row, 'item': item,
        'new_lot': row.lot_date not in lots,                        # 처음 나가는 LOT → 샘플제출 필요
        'fifo_lot': max(later) if later else None,                  # 더 늦은 LOT이 이미 나갔다 → 선입선출 경고
        'boxes': None, 'loose': 0, 'serial_start': None, 'serial_end': None,
        'serials': [], 'issued': set(),                             # 박스별 시리얼과 그중 라벨을 이미 발행한 번호
        'lot_text': row.lot_date.strftime('%Y%m%d'), 'tag_order': 0, 'first_article': False, 'invoice': None,
    }
    if box_qty:
        line['boxes'] = math.ceil(row.quantity / box_qty)
        line['loose'] = row.quantity % box_qty                      # 0이 아니면 마지막 박스가 덜 찬다
        line['serial_start'] = used + 1
        line['serial_end'] = line['serial_start'] + line['boxes'] - 1
    basis = item.design_change_date if item else None
    if not basis or row.lot_date >= basis:
        since = {lot for lot in lots if not basis or lot >= basis}
        order = sorted(since | {row.lot_date}).index(row.lot_date) + 1
        line['first_article'] = not since                           # (설변 이후) 처음 나가는 LOT
        line['tag_order'] = order if order <= FIRST_ARTICLE_LOTS else 0
    return line


def _invoice_check(ship_date, lines):
    """그날 송장(납품 내역)이 올라와 있으면 출하리스트와 품번·LOT·수량을 맞춰 본다 (엑셀 '검증' 시트).

    줄 순서가 아니라 품번+LOT 묶음의 합계로 비교한다. 돌려주는 값: (그날 송장이 있는지, 리스트에 없는 송장 줄)
    """
    invoiced = defaultdict(int)
    grouped = (CustomerShipRecord.objects.filter(customer=CUSTOMER, invoice_date=ship_date)
               .values_list('part_no', 'lot_date').annotate(q=Sum('quantity')).order_by())
    for part_no, lot_date, quantity in grouped:
        invoiced[(part_no, lot_date)] += quantity or 0
    if not invoiced:
        return False, []
    listed = defaultdict(int)
    for line in lines:
        listed[(line['row'].part_no, line['row'].lot_date)] += line['row'].quantity
    for line in lines:
        key = (line['row'].part_no, line['row'].lot_date)
        if key not in invoiced:
            line['invoice'] = {'state': 'missing'}
        elif invoiced[key] == listed[key]:
            line['invoice'] = {'state': 'same'}
        else:
            line['invoice'] = {'state': 'differ', 'quantity': invoiced[key]}
    extra = [{'part_no': part_no, 'lot_date': lot_date, 'quantity': quantity}
             for (part_no, lot_date), quantity in invoiced.items() if (part_no, lot_date) not in listed]
    extra.sort(key=lambda entry: (entry['part_no'], entry['lot_date'] or date.min))
    return True, extra


def shipping_list(ship_date, items):
    """그날 출하리스트. 줄마다 검증(샘플제출)·박스 수·시리얼·초물 여부를 계산한다 (엑셀 '경신 출하리스트').

    위쪽 줄이 아래쪽 줄의 출발점이 된다: 같은 품번·같은 LOT을 두 줄로 넣으면 시리얼이 이어진다.
    시리얼은 라벨 발행내역과 겹치지 않게 매긴다 (shipping_label_log): 이미 발행한 번호 다음부터, 발행한 줄은 찍힌 번호 그대로.
    계산값은 저장하지 않으므로, 납품 내역을 뒤늦게 올리면 그 뒤 날짜의 리스트가 알아서 다시 맞춰진다.
    """
    by_part = {item.part_no: item for item in items}
    lots, used, covered, carried = _lots_before(ship_date, by_part)
    shipped = {part_no: max(part_lots) for part_no, part_lots in lots.items() if part_lots}    # 이 날보다 앞서 나간 가장 늦은 LOT
    lines = []
    rows = list(CustomerShipListRow.objects.filter(customer=CUSTOMER, ship_date=ship_date).order_by('position', 'id'))
    issued = label_state(ship_date, rows)
    for row in rows:
        part_lots = lots[row.part_no]
        before = used[row.part_no][row.lot_date]
        line = _list_line(row, by_part.get(row.part_no), part_lots, before)
        if line['boxes']:
            line['serials'], line['issued'] = issued.serials(row, line['boxes'], before)
            line['serial_start'], line['serial_end'] = line['serials'][0], line['serials'][-1]
            used[row.part_no][row.lot_date] = max(before, line['serial_end'])
        lines.append(line)
        part_lots[row.lot_date] += row.quantity
    has_invoice, extra = _invoice_check(ship_date, lines)
    hints = []                                                      # 입력 칸 아래에 보여 줄 품번별 현재 기준값
    last_lots = {item.part_no: max(lots[item.part_no]) for item in items if lots.get(item.part_no)}
    printed = last_issued(set(last_lots.items()))                   # 발행내역의 마지막 번호가 더 크면 그 값
    for item in items:
        last_lot = last_lots.get(item.part_no)
        serial = None
        if last_lot and item.box_qty:
            serial = max(used[item.part_no][last_lot], printed.get((item.part_no, last_lot), 0)) or None
        hints.append({'item': item, 'last_lot': last_lot, 'last_serial': serial,
                      'shipped_lot': shipped.get(item.part_no)})
    return {
        'lines': lines, 'hints': hints, 'covered': covered, 'carried': carried,
        'has_invoice': has_invoice, 'invoice_extra': extra,
        'total_quantity': sum(line['row'].quantity for line in lines),
        'total_boxes': sum(line['boxes'] or 0 for line in lines),
        'sample_count': sum(1 for line in lines if line['new_lot']),
        'fifo_count': sum(1 for line in lines if line['fifo_lot']),
        'invoice_problems': len(extra) + sum(1 for line in lines
                                             if line['invoice'] and line['invoice']['state'] != 'same'),
    }


LIST_GAPS = 'cship_list_gaps'         # 세션: 방금 뺀 줄의 자리 {'출하일|품번': 바로 윗줄 번호(맨 위였으면 0)}


def _day_rows(ship_date):
    return CustomerShipListRow.objects.filter(customer=CUSTOMER, ship_date=ship_date).order_by('position', 'id')


def place_list_row(row, after_id=None):
    """새로 넣은 줄 row를 그날 리스트의 제자리에 놓고, 그날 줄들의 자리 번호를 1부터 다시 매긴다.

    - 같은 품번이 이미 있으면 그 줄들 옆에 LOT 순으로 끼운다 (같은 LOT이면 먼저 넣은 줄 아래: 시리얼이 이어진다).
    - 같은 품번이 없고 after_id가 있으면(그 품번의 줄을 방금 뺐던 자리) 그 줄 바로 아래, 0이면 맨 위.
    - 그 밖에는 같은 도착처 줄들의 맨 아래. 그 도착처 줄이 아직 없으면 사외창고 → 송도공장 → 베트남 순서에 맞는 자리.
    """
    others = [other for other in _day_rows(row.ship_date) if other.pk != row.pk]
    same = [index for index, other in enumerate(others) if other.part_no == row.part_no]
    at = len(others)
    if same:
        at = same[0]
        for index in same:
            if others[index].lot_date <= row.lot_date:
                at = index + 1
    elif after_id == 0:
        at = 0
    elif after_id:
        at = next((index + 1 for index, other in enumerate(others) if other.pk == after_id), len(others))
    else:
        order = list(DESTINATIONS)
        rank = {code: number for number, code in enumerate(order)}
        mine = rank.get(row.destination, len(order))
        together = [index for index, other in enumerate(others) if other.destination == row.destination]
        if together:
            at = together[-1] + 1
        else:
            at = next((index for index, other in enumerate(others)
                       if rank.get(other.destination, len(order)) > mine), len(others))
    others.insert(at, row)
    moved = []
    for number, entry in enumerate(others, start=1):
        if entry.position != number:
            entry.position = number
            moved.append(entry)
    CustomerShipListRow.objects.bulk_update(moved, ['position'])


def _month_start(day):
    return day.replace(day=1)


def _add_months(day, count):
    index = day.year * 12 + day.month - 1 + count
    return date(index // 12, index % 12 + 1, 1)


def _next_workday(day):
    day += timedelta(days=1)
    while day.weekday() >= 5:
        day += timedelta(days=1)
    return day


def erp_shipped(part_nos):
    """포털 납품(품번·송장일자별 합계)마다 ERP에서도 출고 처리됐는지 맞춰 본다. 읽기만 한다.

    ERP 고객출고(OUT_ERP 이력)에는 송장번호·LOT이 없어서 품번과 수량으로 짝짓는다. ERP 출고일은 거의 항상 송장일의
    다음 영업일이다 (2026년 운영 자료: 하루 뒤 717건, 주말을 낀 3일 뒤 103건, 같은 날은 1건). 그래서
      1) 다음 영업일에 같은 수량의 ERP 출고가 있으면 그것과 짝짓고,
      2) 남은 것은 송장일 순서대로, 당일~ERP_MATCH_DAYS일 안의 같은 수량 ERP 출고 중 아직 안 쓴 가장 이른 것과 짝짓는다.
    ERP 출고 하나는 한 번만 쓴다. 1)을 먼저 하므로, 매일 같은 수량이 나가는 품목에서 ERP 출고가 하루 빠져도
    그 뒤 날짜들이 한 칸씩 밀려 짝지어지지 않는다.
    돌려주는 값: ({(품번, 송장일): ERP 출고일}, ERP 출고 자료가 있는 첫날 또는 None)
    """
    erp = defaultdict(lambda: defaultdict(int))
    rows = (MaterialTransaction.objects.filter(transaction_type='OUT_ERP', part__part_no__in=list(part_nos))
            .values_list('part__part_no', 'date', 'quantity'))
    for part_no, moment, quantity in rows:
        day = timezone.localtime(moment).date() if timezone.is_aware(moment) else moment.date()
        erp[part_no][day] += -int(quantity)                           # 출고는 음수로 적혀 있다
    since = min((day for days in erp.values() for day in days), default=None)
    if since is None:
        return {}, None
    shipped = defaultdict(lambda: defaultdict(int))
    # ERP 출고 자료 첫날의 출고는 그 며칠 전 송장일 것이므로, 그만큼 앞선 납품부터 본다
    grouped = (CustomerShipRecord.objects.filter(customer=CUSTOMER, part_no__in=list(erp),
                                                 invoice_date__gte=since - timedelta(days=ERP_MATCH_DAYS))
               .values_list('part_no', 'invoice_date').annotate(q=Sum('quantity')).order_by())
    for part_no, invoice_date, quantity in grouped:
        shipped[part_no][invoice_date] += quantity or 0
    matched = {}
    for part_no, days in shipped.items():
        free = erp[part_no]
        waiting = []
        for day in sorted(days):
            expected = _next_workday(day)
            if free.get(expected) == days[day]:
                matched[(part_no, day)] = expected
                del free[expected]
            else:
                waiting.append(day)
        for day in waiting:
            hit = next((day + timedelta(days=n) for n in range(ERP_MATCH_DAYS + 1)
                        if free.get(day + timedelta(days=n)) == days[day]), None)
            if hit:
                matched[(part_no, day)] = hit
                del free[hit]
    return matched, since


def shipping_matrix(items, month, view='day', only_shipped=False, period=None):
    """품목 × 날짜(또는 월) 출하수량 표. view='day'는 그 달의 날짜별, 'month'는 그 달까지 12개월,
    'range'는 period=(시작일, 끝일)로 지정한 기간의 날짜별.

    줄마다 cells(수량)와 같은 순서의 marks가 있다: ERP에서도 출고 처리된 칸이면 안내 글, 아니면 빈 글자.
    월별 보기에서는 그 달의 출하가 모두 처리됐을 때만 표시한다.
    """
    if view == 'month':
        first = _add_months(month, -11)
        last = _add_months(month, 1) - timedelta(days=1)
        columns = [_add_months(first, n) for n in range(12)]
        bucket = _month_start
    else:
        first, last = period if view == 'range' and period else (month, _add_months(month, 1) - timedelta(days=1))
        columns = [first + timedelta(days=n) for n in range((last - first).days + 1)]
        bucket = (lambda day: day)
    sums = defaultdict(int)
    days = defaultdict(list)                                            # 칸마다 그 안에 든 송장일들
    grouped = (CustomerShipRecord.objects.filter(customer=CUSTOMER, invoice_date__gte=first, invoice_date__lte=last)
               .values_list('part_no', 'invoice_date').annotate(q=Sum('quantity')).order_by())
    for part_no, invoice_date, quantity in grouped:
        sums[(part_no, bucket(invoice_date))] += quantity or 0
        days[(part_no, bucket(invoice_date))].append(invoice_date)
    erp_dates, erp_since = erp_shipped({part_no for (part_no, _) in sums})
    if only_shipped and view != 'month':
        shipped = {column for (_, column) in sums}
        columns = [column for column in columns if column in shipped]
    known = {item.part_no for item in items}
    extra = sorted({part_no for (part_no, _) in sums if part_no not in known})
    def mark(part_no, column):
        inside = days.get((part_no, column))
        if not inside or not all((part_no, day) in erp_dates for day in inside):
            return ''
        if view == 'month':
            return f'이 달 출하 {len(inside)}일 모두 ERP 출고 처리'
        return f"ERP 출고 {erp_dates[(part_no, inside[0])]:%Y-%m-%d}"

    rows = []
    erp_done = erp_open = 0
    for item, part_no in [(item, item.part_no) for item in items] + [(None, part_no) for part_no in extra]:
        cells = [sums.get((part_no, column), 0) for column in columns]
        marks = [mark(part_no, column) for column in columns]
        for column in columns:                                          # 처리 현황은 송장일 단위로 센다
            for day in days.get((part_no, column), ()):
                if (part_no, day) in erp_dates:
                    erp_done += 1
                elif erp_since and day >= erp_since:                    # 그 전 출하는 ERP 자료가 없어 알 수 없다
                    erp_open += 1
        rows.append({'item': item, 'part_no': part_no, 'cells': cells, 'marks': marks, 'total': sum(cells),
                     'pairs': list(zip(cells, marks))})
    totals = [sum(row['cells'][index] for row in rows) for index in range(len(columns))]
    # 칸 너비를 모두 같게: 표에서 가장 긴 숫자(날짜별 합계)가 들어갈 만큼만 잡는다.
    # 굵은 숫자 한 자 0.48rem, 쉼표 0.26rem, 칸 안쪽 여백과 여유 1.15rem (화면에서 잰 값)
    widest = max([f'{value:,}' for value in totals] + ['000,000'], key=len)
    digits = sum(letter.isdigit() for letter in widest)
    return {'columns': columns, 'rows': rows, 'totals': totals, 'grand_total': sum(totals),
            'first': first, 'last': last, 'erp_since': erp_since, 'erp_done': erp_done, 'erp_open': erp_open,
            'erp_unknown': bool(erp_since and first < erp_since) or erp_since is None,
            'column_rem': round(digits * 0.48 + (len(widest) - digits) * 0.26 + 1.15, 2)}


# ---------------------------------------------------------------------------
# 화면
# ---------------------------------------------------------------------------
def _back(tab='info', **params):
    query = '&'.join([f'tab={tab}'] + [f'{key}={quote(str(value))}' for key, value in params.items() if value])
    return redirect(f"{reverse('material:customer_shipping')}?{query}")


def _parse_month(text, fallback):
    try:
        year, month = str(text).split('-')[:2]
        return date(int(year), int(month), 1)
    except (ValueError, TypeError):
        return _month_start(fallback)


def _search_word(request):
    """기준정보·해외출하 현황의 검색 칸에 친 글자 (주소의 q)."""
    return (request.GET.get('q') or '').strip()[:50]


def _items():
    return list(CustomerShipItem.objects.filter(customer=CUSTOMER))


def _matrix_from_request(request, items, last_invoice):
    """출하 현황의 보기 방식과 기간을 주소에서 읽는다. view=range면 from·to(날짜)로 기간을 정한다.

    기간이 비었으면 보던 달 전체, 앞뒤가 바뀌었으면 바로잡고, MAX_RANGE_DAYS일을 넘으면 시작일부터 그만큼만 보여 준다
    (잘랐으면 matrix['range_cut']이 참).
    """
    today = timezone.localdate()
    month = _parse_month(request.GET.get('month'), last_invoice or today)
    view = request.GET.get('view') if request.GET.get('view') in ('month', 'range') else 'day'
    only_shipped = request.GET.get('only') == '1'
    period, cut = None, False
    if view == 'range':
        first = _day(request.GET.get('from')) or month
        last = _day(request.GET.get('to')) or max(first, _add_months(month, 1) - timedelta(days=1))
        if last < first:
            first, last = last, first
        if (last - first).days >= MAX_RANGE_DAYS:
            last, cut = first + timedelta(days=MAX_RANGE_DAYS - 1), True
        period, month = (first, last), _month_start(last)
    matrix = shipping_matrix(items, month, view, only_shipped, period)
    matrix['range_cut'] = cut
    return month, view, only_shipped, matrix


@wms_permission_required(VIEW, EDIT)
def customer_shipping(request):
    tab = request.GET.get('tab') if request.GET.get('tab') in TABS else 'list'
    items = _items()
    today = timezone.localdate()
    records = CustomerShipRecord.objects.filter(customer=CUSTOMER)
    last_invoice = records.aggregate(d=Max('invoice_date'))['d']
    context = {
        'tab': tab, 'customer': CUSTOMER, 'can_edit': has_permission(request.user, EDIT),
        'last_invoice': last_invoice, 'record_count': records.count(), 'item_count': len(items),
        'first_article_lots': FIRST_ARTICLE_LOTS, 'destinations': SHIP_DESTINATIONS,
        'max_paste_chars': MAX_PASTE_CHARS, 'erp_match_days': ERP_MATCH_DAYS,
        'max_range_days': MAX_RANGE_DAYS,
    }
    pending = _pending()
    if pending:
        context['pending'] = pending_state(pending)
    if tab == 'list':
        from .shipping_close import closed_state, unclosed_days      # 그 모듈이 이 파일을 쓰므로 여기서 불러온다
        ship_date = _day(request.GET.get('date')) or today
        unclosed_count, unclosed = unclosed_days(today)
        recent = (CustomerShipListRow.objects.filter(customer=CUSTOMER).values_list('ship_date', flat=True)
                  .distinct().order_by('-ship_date')[:6])
        ship = shipping_list(ship_date, items)
        from .order_backlog import left_by_part                  # 그 모듈이 이 파일을 쓰므로 여기서 불러온다
        from .shipping_spread import plan_rows
        backlog_left = left_by_part(items)                       # 입력 칸 안내에 보여 줄 발주 잔량
        day_plan = plan_rows(ship_date)                          # 그리고 이 날 출하 계획 (박스 수·파렛트)
        for hint in ship['hints']:
            hint['left'], hint['left_boxes'] = backlog_left.get(hint['item'].part_no, (None, None))
            part_plan = day_plan.get(hint['item'].part_no, [])
            hint['plan_boxes'] = sum(row.boxes for row in part_plan) or ''
            hint['plan_pallets'] = ', '.join(str(number) for number in sorted({row.pallet_no for row in part_plan
                                                                               if row.pallet_no}))
        # 입력 칸에 남겨 둘 값: 방금 넣은 품번, 그리고 이 날 리스트에 마지막으로 넣은 줄의 도착처
        keep_part = request.GET.get('part')
        keep_dest = request.GET.get('dest')
        if keep_dest not in DESTINATIONS:
            keep_dest = ship['lines'][-1]['row'].destination if ship['lines'] else ''
        context.update({
            'ship': ship, 'ship_date': ship_date, 'today': today,
            'list_part': keep_part if any(item.part_no == keep_part for item in items) else '',
            'list_dest': keep_dest,
            'prev_day': ship_date - timedelta(days=1), 'next_day': ship_date + timedelta(days=1),
            'recent_dates': list(recent),
            'pending_here': bool(pending) and ship_date in context['pending']['days'],
            'list_close': closed_state(ship_date), 'unclosed_count': unclosed_count, 'unclosed_days': unclosed,
        })
    elif tab == 'backlog':
        from .order_backlog import backlog_status                # 그 모듈이 이 파일을 쓰므로 여기서 불러온다
        word = _search_word(request)
        show_all = request.GET.get('all') == '1'
        plan_date = _day(request.GET.get('date')) or today
        backlog = backlog_status(items, word, show_all, plan_date)
        context.update({'backlog': backlog, 'backlog_all': show_all, 'search_word': word,
                        'search_parts': backlog['parts'], 'today': today, 'plan_date': plan_date,
                        'plan_prev': plan_date - timedelta(days=1), 'plan_next': plan_date + timedelta(days=1)})
    elif tab == 'info':
        rows, unknown = shipping_summary(items)
        month_start = _month_start(today)
        context.update({
            'rows': rows, 'unknown_parts': unknown,
            'shipped_item_count': sum(1 for row in rows if row['total']),
            'month_total': records.filter(invoice_date__gte=month_start).aggregate(q=Sum('quantity'))['q'] or 0,
            'month_label': month_start,
            'tag_count': sum(1 for row in rows if row['state'] in ('tag', 'changed')),
        })
        from .shipping_history import history_context            # 그 모듈이 이 파일을 쓰므로 여기서 불러온다
        context.update(history_context(request, items))
    elif tab == 'status':
        month, view, only_shipped, matrix = _matrix_from_request(request, items, last_invoice)
        context.update({
            'matrix': matrix, 'month': month, 'view': view, 'only_shipped': only_shipped,
            'prev_month': _add_months(month, -1), 'next_month': _add_months(month, 1),
        })
    elif tab == 'overseas':
        from .overseas_orders import STATES, overseas_status      # 그 모듈이 이 파일을 쓰므로 여기서 불러온다
        state = request.GET.get('state') if request.GET.get('state') in dict(STATES) else ''
        word = _search_word(request)
        overseas = overseas_status(state, word)
        context.update({'overseas': overseas, 'overseas_state': state, 'overseas_states': STATES,
                        'search_word': word, 'search_parts': overseas['parts']})
    elif tab == 'items':
        word = _search_word(request)
        upper = word.upper()
        context.update({
            'items': [item for item in items
                      if upper in item.part_no.upper() or upper in item.customer_part_no.upper()
                      or upper in (item.part_name or '').upper()] if word else items,
            'search_word': word,
            'search_parts': [{'code': item.part_no, 'name': item.part_name,
                              'also': item.customer_part_no if item.customer_part_no != item.part_no else ''}
                             for item in items],
        })
    else:
        from .shipping_close import recent_events
        uploads = list(CustomerShipUpload.objects.filter(customer=CUSTOMER).select_related('uploaded_by')[:50])
        context.update({'uploads': uploads, 'latest_upload_id': uploads[0].pk if uploads else None,
                        'list_events': recent_events()})
    return render(request, 'material/customer_shipping.html', context)


@require_POST
@wms_permission_required(EDIT)
def customer_shipping_list_add(request):
    """출하리스트에 한 줄 추가 (엑셀의 입력 줄 + [추가] 매크로). 검증·시리얼은 화면에서 계산해 보여 준다."""
    ship_date = _day(request.POST.get('ship_date'))
    if ship_date is None:
        messages.error(request, '출하일을 확인해 주세요.')
        return _back('list')

    keep = {}                                           # 돌아간 화면의 입력 칸에 남겨 둘 값 (품번·도착처)

    def back(text=None):
        if text:
            messages.error(request, text)
        return _back('list', date=ship_date.isoformat(), **keep)

    from .shipping_close import closed_state
    if closed_state(ship_date):
        return back(f'{ship_date:%Y-%m-%d} 출하리스트는 마감되어 줄을 넣을 수 없습니다. 고치려면 먼저 [마감 해제]를 눌러 주세요.')
    code = _text(request.POST.get('part_no'), 50)
    if not code:
        return back('품번을 넣어 주세요.')
    known = CustomerShipItem.objects.filter(customer=CUSTOMER)
    item = known.filter(part_no=code).first() or known.filter(customer_part_no=code).first()
    if item is None:
        return back(f"'{code}'은(는) 기준정보에 없는 품번입니다. 기준정보 탭에서 먼저 등록해 주세요.")
    keep['part'] = item.part_no                         # 같은 품번을 이어서 넣는 일이 많다
    if request.POST.get('destination') in DESTINATIONS:
        keep['dest'] = request.POST.get('destination')
    if not item.box_qty:
        return back(f'{item.part_no}은(는) 박스 포장수량이 없어 박스 수와 시리얼을 계산할 수 없습니다. '
                    '기준정보에서 먼저 넣어 주세요.')
    lot_date = _day(request.POST.get('lot_date'))
    if lot_date is None:
        return back('LOT(제조일)을 날짜로 넣어 주세요.')
    if lot_date > ship_date:
        return back(f'LOT(제조일) {lot_date:%Y-%m-%d}이 출하일 {ship_date:%Y-%m-%d}보다 늦습니다. 날짜를 확인해 주세요.')
    # 선입선출: 더 늦은 LOT이 앞선 날짜에 이미 나갔으면 넣지 않는다. 같은 날 리스트 안에서는 LOT 순으로 놓이므로 걸리지 않는다.
    shipped_lots = _lots_before(ship_date, {item.part_no: item})[0].get(item.part_no) or {}
    later = max((lot for lot in shipped_lots if lot > lot_date), default=None)
    if later:
        return back(f'선입선출: {item.part_no}은(는) 더 늦은 LOT {later:%Y-%m-%d}이 이미 출하되어 '
                    f'LOT {lot_date:%Y-%m-%d}은(는) 넣을 수 없습니다. LOT을 확인해 주세요.')
    quantity_text = (request.POST.get('quantity') or '').strip()
    boxes_text = (request.POST.get('boxes') or '').strip()
    if quantity_text:
        quantity = _whole(quantity_text)
    else:                                               # 수량을 비우면 박스 수 × 박스 포장수량
        boxes = _whole(boxes_text) if boxes_text else None
        quantity = boxes * item.box_qty if boxes else None
    if not quantity:
        return back('박스 수나 수량을 1 이상의 정수로 넣어 주세요.')
    destination = request.POST.get('destination')
    if destination not in DESTINATIONS:                 # 안 골랐으면 그 품목의 기본 도착처
        destination = item.destination
    keep['dest'] = destination
    gaps = dict(request.session.get(LIST_GAPS) or {})
    after_id = gaps.pop(f'{ship_date.isoformat()}|{item.part_no}', None)        # 이 품번의 줄을 방금 뺐으면 그 자리로
    with transaction.atomic():
        row = CustomerShipListRow.objects.create(customer=CUSTOMER, ship_date=ship_date, part_no=item.part_no,
                                                 lot_date=lot_date, quantity=quantity, destination=destination,
                                                 created_by=request.user)
        place_list_row(row, after_id)
    if after_id is not None:
        request.session[LIST_GAPS] = gaps
    line = next(entry for entry in shipping_list(ship_date, [item])['lines'] if entry['row'].pk == row.pk)
    messages.success(request, f"{item.part_no} · LOT {lot_date:%Y-%m-%d} · {quantity:,}개를 넣었습니다"
                              f" ({DESTINATIONS[destination]}). "
                              f"박스 {line['boxes']:,}개, 시리얼 {line['serial_start']}~{line['serial_end']}"
                              f"{', 샘플제출 필요' if line['new_lot'] else ''}.")
    return back()


@require_POST
@wms_permission_required(EDIT)
def customer_shipping_list_delete(request, row_id):
    row = get_object_or_404(CustomerShipListRow, pk=row_id, customer=CUSTOMER)
    ship_date = row.ship_date
    label = f'{row.part_no} · LOT {row.lot_date:%Y-%m-%d} · {row.quantity:,}개'
    from .shipping_close import closed_state, record_event
    if closed_state(ship_date):
        messages.error(request, f'{ship_date:%Y-%m-%d} 출하리스트는 마감되어 줄을 뺄 수 없습니다. '
                                '고치려면 먼저 [마감 해제]를 눌러 주세요.')
        return _back('list', date=ship_date.isoformat())
    # 라벨을 발행한 줄은 발행을 취소하기 전에는 뺄 수 없다: 그냥 빼면 뽑아 둔 라벨의 번호가 주인 없이 남는다
    line = next((entry for entry in shipping_list(ship_date, _items())['lines'] if entry['row'].pk == row.pk), None)
    if line and line['issued']:
        messages.error(request, f'{label} 줄은 라벨 {len(line["issued"]):,}장이 발행되어 있어 뺄 수 없습니다. '
                                '[라벨] 화면에서 이 줄을 골라 [발행 취소]를 한 뒤 빼 주세요.')
        return _back('list', date=ship_date.isoformat())
    day_rows = list(_day_rows(ship_date))
    if not any(other.part_no == row.part_no for other in day_rows if other.pk != row.pk):
        # 이 품번의 마지막 줄을 빼는 것이면 자리를 기억해 둔다: 고쳐서 다시 넣을 때 맨 아래가 아니라 제자리로 들어가게
        index = next(number for number, other in enumerate(day_rows) if other.pk == row.pk)
        gaps = dict(request.session.get(LIST_GAPS) or {})
        gaps[f'{ship_date.isoformat()}|{row.part_no}'] = day_rows[index - 1].pk if index else 0
        request.session[LIST_GAPS] = dict(list(gaps.items())[-30:])
    with transaction.atomic():
        row.delete()
        record_event(ship_date, 'remove', f'{label} · {DESTINATIONS.get(row.destination, row.destination)}', request.user)
    messages.success(request, f'{label} 줄을 출하리스트에서 뺐습니다. 아래 줄의 시리얼은 다시 계산됩니다.')
    return _back('list', date=ship_date.isoformat())


@require_POST
@wms_permission_required(EDIT)
def customer_shipping_upload(request):
    tab = request.POST.get('tab') if request.POST.get('tab') in TABS else 'info'
    back_date = _day(request.POST.get('date')) if tab == 'list' else None    # 출하리스트에서 올렸으면 보던 날짜로

    def back():
        return _back(tab, date=back_date.isoformat() if back_date else '')

    if _pending():
        messages.error(request, '확인 대기 중인 파일이 있습니다. 화면 위의 카드에서 먼저 넣거나 버린 뒤에 올려 주세요.')
        return back()
    upload_file = request.FILES.get('file')
    pasted = request.POST.get('pasted') or ''
    by_paste = not upload_file and bool(pasted.strip())      # 파일 대신 엑셀에서 복사한 내용을 붙여넣어 올린 경우
    if upload_file and pasted.strip():
        messages.error(request, '파일과 붙여넣기 중 하나만 써 주세요. 둘 다 들어 있어서 올리지 않았습니다.')
        return back()
    if not upload_file and not by_paste:
        messages.error(request, '올릴 파일을 고르거나, 엑셀에서 복사한 내용을 붙여넣어 주세요.')
        return back()
    if by_paste:
        name = PASTE_NAME
        if len(pasted) > MAX_PASTE_CHARS:
            messages.error(request, '붙여넣은 내용이 너무 많습니다. 이만큼 많은 자료는 엑셀 파일로 올려 주세요.')
            return back()
        try:
            workbook = read_pasted_table(pasted)
        except ValueError as error:
            messages.error(request, str(error))
            return back()
    else:
        name = upload_file.name or ''
        if not name.lower().endswith(('.xlsx', '.xlsm')):
            messages.error(request, '엑셀 파일(.xlsx, .xlsm)만 올릴 수 있습니다. 옛 형식(.xls)이나 CSV는 엑셀에서 '
                                    '"다른 이름으로 저장 → Excel 통합 문서(.xlsx)"로 바꿔서 올려 주세요.')
            return back()
        if upload_file.size > MAX_UPLOAD_BYTES:
            messages.error(request, '파일이 너무 큽니다 (30MB 초과).')
            return back()
        try:
            workbook = openpyxl.load_workbook(upload_file, read_only=True, data_only=True, keep_links=False)
        except Exception:
            messages.error(request, '엑셀 파일을 열지 못했습니다. 파일이 손상됐거나 암호가 걸려 있는지 확인해 주세요.')
            return back()
    try:
        sheet_name, rows, problems = read_delivery_rows(workbook)
        master_items = read_master_items(workbook)
    except ValueError as error:
        messages.error(request, '붙여넣은 내용에서 납품 내역 표를 찾지 못했습니다. 머리글 줄(업체품번·납품수량·제조 LOT·'
                                '송장번호·송장일자가 있는 줄)까지 함께 복사했는지 확인해 주세요.' if by_paste else str(error))
        return back()
    finally:
        workbook.close()
    if not rows:
        messages.error(request, '붙여넣은 내용에서 읽을 수 있는 납품 내역이 없습니다. 머리글 아래의 자료 줄도 함께 '
                                '복사했는지 확인해 주세요.' if by_paste
                       else f"'{sheet_name}' 시트에서 읽을 수 있는 납품 내역이 없습니다.")
        return back()
    fresh = new_delivery_rows(rows)
    gaps = upload_gaps(fresh)
    if gaps:
        # 출하리스트와 다르면 넣지 않고 먼저 보여 준다. 넣을지 버릴지는 사용자가 카드에서 고른다.
        hold_upload(rows, fresh, master_items, name, request.user)
        messages.warning(request, f'{"붙여넣은 내용" if by_paste else "올린 파일"}이 출하리스트와 {len(gaps)}곳 다릅니다. '
                                  '아직 납품 내역에 넣지 않았습니다. '
                                  '아래 확인 대기 카드에서 내용을 보고 넣거나 버려 주세요.')
        return _back('list', date=gaps[0]['ship_date'].isoformat())
    upload = save_delivery_rows(rows, name, request.user)
    made_items = add_missing_items(master_items, request.user) if master_items else 0
    source = f'붙여넣은 {upload.total_rows:,}줄' if by_paste else f"'{sheet_name}' 시트 {upload.total_rows:,}줄"
    text = f"{source} 중 새로 넣은 줄 {upload.new_rows:,}건, 이미 있어서 뺀 줄 {upload.duplicate_rows:,}건"
    if made_items:
        text += f", 품목 기준정보 {made_items}개 추가"
    messages.success(request, text + '.')
    if problems:
        shown = ', '.join(map(str, problems[:10])) + (' …' if len(problems) > 10 else '')
        where = '붙여넣은 내용의 줄 번호' if by_paste else '엑셀 줄 번호'
        messages.warning(request, f'읽지 못해 건너뛴 줄 {len(problems)}건 ({where}: {shown}). '
                                  '업체품번·송장번호·납품수량·송장일자 중 빈 칸이 있는 줄입니다.')
    return back()


@require_POST
@wms_permission_required(EDIT)
def customer_shipping_upload_cancel(request, upload_id):
    upload = get_object_or_404(CustomerShipUpload, pk=upload_id, customer=CUSTOMER)
    latest = CustomerShipUpload.objects.filter(customer=CUSTOMER).first()
    if not latest or latest.pk != upload.pk:
        # 뒤에 올린 파일이 같은 줄을 '중복'으로 건너뛰었을 수 있어, 가장 마지막 것만 되돌릴 수 있게 한다.
        messages.error(request, '가장 마지막에 올린 것만 취소할 수 있습니다.')
        return _back('uploads')
    count = upload.records.count()
    upload.delete()
    messages.success(request, f'마지막 올리기를 취소했습니다. 납품 내역 {count:,}건을 뺐습니다.')
    return _back('uploads')


def _back_to_posted_tab(request):
    """확인 대기 카드는 모든 탭에 나오므로, 단추를 누른 탭(출하리스트면 보던 날짜)으로 돌아간다."""
    tab = request.POST.get('tab') if request.POST.get('tab') in TABS else 'list'
    day = _day(request.POST.get('date')) if tab == 'list' else None
    return _back(tab, date=day.isoformat() if day else '')


@require_POST
@wms_permission_required(EDIT)
def customer_shipping_pending_confirm(request, pending_id):
    """확인 대기 파일을 납품 내역에 넣는다 (출하리스트와 달라도 전산이 맞다고 본 경우 포함)."""
    pending = CustomerShipPendingUpload.objects.filter(pk=pending_id, customer=CUSTOMER).first()
    if not pending:
        messages.error(request, '확인 대기 중인 파일이 없습니다. 이미 넣었거나 버린 파일입니다.')
        return _back_to_posted_tab(request)
    upload, made_items = confirm_pending(pending, request.user)
    text = (f"'{upload.file_name}' {upload.total_rows:,}줄 중 새로 넣은 줄 {upload.new_rows:,}건, "
            f"이미 있어서 뺀 줄 {upload.duplicate_rows:,}건")
    if made_items:
        text += f", 품목 기준정보 {made_items}개 추가"
    messages.success(request, text + '.')
    return _back_to_posted_tab(request)


@require_POST
@wms_permission_required(EDIT)
def customer_shipping_pending_discard(request, pending_id):
    """확인 대기 파일을 버린다. 납품 내역에는 아무것도 들어가지 않는다."""
    pending = CustomerShipPendingUpload.objects.filter(pk=pending_id, customer=CUSTOMER).first()
    if not pending:
        messages.error(request, '확인 대기 중인 파일이 없습니다. 이미 넣었거나 버린 파일입니다.')
        return _back_to_posted_tab(request)
    name = pending.file_name
    pending.delete()
    messages.success(request, f"확인 대기 중이던 '{name}'을(를) 버렸습니다. 납품 내역에는 넣지 않았습니다.")
    return _back_to_posted_tab(request)


@require_POST
@wms_permission_required(EDIT)
def customer_shipping_item_save(request):
    item_id = request.POST.get('item_id')
    item = get_object_or_404(CustomerShipItem, pk=item_id, customer=CUSTOMER) if item_id else None
    part_no = _text(request.POST.get('part_no'), 50)
    if not part_no:
        messages.error(request, '진영 품번은 꼭 넣어야 합니다.')
        return _back('items')
    clash = CustomerShipItem.objects.filter(customer=CUSTOMER, part_no=part_no)
    if item:
        clash = clash.exclude(pk=item.pk)
    if clash.exists():
        messages.error(request, f'진영 품번 {part_no}은(는) 이미 등록돼 있습니다.')
        return _back('items')
    numbers = {}
    for field, label in (('box_qty', '박스 포장수량'), ('pack_qty', '소포장 수량'), ('max_stack', '최대 적재 단수'),
                         ('sort_order', '표시 순서')):
        raw = (request.POST.get(field) or '').strip()
        value = _int(raw) if raw else 0
        if value is None or value < 0:
            messages.error(request, f'{label}은(는) 0 이상의 숫자로 넣어 주세요.')
            return _back('items')
        numbers[field] = value
    change_text = (request.POST.get('design_change_date') or '').strip()
    change_date = _day(change_text) if change_text else None
    if change_text and change_date is None:
        messages.error(request, '설변일 날짜 형식이 올바르지 않습니다.')
        return _back('items')
    if item is None:
        item = CustomerShipItem(customer=CUSTOMER)
        if not numbers['sort_order']:
            last = CustomerShipItem.objects.filter(customer=CUSTOMER).aggregate(m=Max('sort_order'))['m'] or 0
            numbers['sort_order'] = last + 10
    item.part_no = part_no
    item.customer_part_no = _text(request.POST.get('customer_part_no'), 50) or part_no
    item.part_name = _text(request.POST.get('part_name'), 200)
    item.group = _text(request.POST.get('group'), 50)
    item.box_type = _text(request.POST.get('box_type'), 30)
    item.mass_production = _text(request.POST.get('mass_production'), 30)
    item.design_change_date = change_date
    destination = request.POST.get('destination')
    if destination in DESTINATIONS:                     # 칸이 없는 옛 화면에서 저장해도 기존 값을 지키도록
        item.destination = destination
    for field, value in numbers.items():
        setattr(item, field, value)
    item.updated_by = request.user
    item.save()
    messages.success(request, f'{item.customer_part_no} 기준정보를 저장했습니다.')
    return _back('items')


@require_POST
@wms_permission_required(EDIT)
def customer_shipping_item_delete(request, item_id):
    item = get_object_or_404(CustomerShipItem, pk=item_id, customer=CUSTOMER)
    label = item.customer_part_no
    item.delete()
    messages.success(request, f'{label} 기준정보를 지웠습니다. 납품 내역은 그대로 남아 있습니다.')
    return _back('items')


# ---------------------------------------------------------------------------
# 엑셀 내려받기
# ---------------------------------------------------------------------------
HEAD_FONT = Font(bold=True, color='FFFFFF')
HEAD_FILL = PatternFill('solid', fgColor='374151')


def _hide_text_number_marks(data, cells):
    """'숫자가 글자로 저장됨' 초록 삼각형을 그 칸들에서 끈다 (LOT 변환은 원래 양식에서도 글자다).

    openpyxl에는 이 설정을 쓰는 기능이 없어서, 저장한 파일의 첫 시트에 한 줄을 끼워 넣는다.
    """
    mark = f'<ignoredErrors><ignoredError sqref="{cells}" numberStoredAsText="1"/></ignoredErrors>'.encode()
    result = BytesIO()
    with zipfile.ZipFile(BytesIO(data)) as source, zipfile.ZipFile(result, 'w', zipfile.ZIP_DEFLATED) as target:
        for info in source.infolist():
            content = source.read(info.filename)
            if info.filename == 'xl/worksheets/sheet1.xml' and b'<ignoredErrors' not in content:
                content = content.replace(b'</worksheet>', mark + b'</worksheet>')
            target.writestr(info, content)
    return result.getvalue()


def _sheet_response(workbook, file_name, text_number_cells=None):
    buffer = BytesIO()
    workbook.save(buffer)
    data = buffer.getvalue()
    if text_number_cells:
        data = _hide_text_number_marks(data, text_number_cells)
    response = HttpResponse(data, content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    response['Content-Disposition'] = f"attachment; filename*=UTF-8''{quote(file_name)}"
    return response


def _write_table(sheet, headers, rows, text_columns, widths):
    """머리글 한 줄 + 자료. text_columns의 칸은 '='로 시작해도 수식이 아니라 글자로 둔다."""
    sheet.append(headers)
    for cell in sheet[1]:
        cell.font, cell.fill = HEAD_FONT, HEAD_FILL
        cell.alignment = Alignment(horizontal='center', vertical='center')
    for row_no, values in enumerate(rows, 2):
        for column, value in enumerate(values, 1):
            cell = sheet.cell(row_no, column, value)
            if column in text_columns:
                cell.data_type = 's'
            elif isinstance(value, (int, float)):
                cell.number_format = '#,##0'
            elif isinstance(value, date):
                cell.number_format = 'yyyy-mm-dd'
    for index, width in enumerate(widths, 1):
        sheet.column_dimensions[get_column_letter(index)].width = width
    sheet.freeze_panes = 'A2'


# 엑셀 '경신 출하리스트' 양식 (MASTER 파일 '출하정보' 시트 P7:X43에서 옮긴 값)
LIST_HEADERS = ['부품품번', 'LOT', '검증', '수량', '라벨발행\n(박스수량)', '시리얼(시작)', '시리얼(종료)', '초물여부', 'LOT 변환']
LIST_WIDTHS = [19.14, 15.43, 13, 15.43, 15.43, 13, 13, 10.71, 16.14]
LIST_FORM_ROWS = 35                                     # 빈 줄까지 포함한 양식의 줄 수
LIST_CALC_COLUMNS = (3, 5, 6, 7, 8, 9)                  # 계산으로 채워지는 칸 → 옅은 회색
LIST_NUMBER = '_-* #,##0_-;\\-* #,##0_-;_-* "-"_-;_-@_-'
DESTINATION_FILLS = {'songdo': 'B5E6A2', 'vietnam': 'F6C6AD'}      # 수량 칸 색: 송도공장 녹색, 베트남 주황색

# '검증 양식' (사용자가 쓰던 '경신 출하등록.xlsx'와 같은 구성): 출하리스트 오른쪽에 대조 칸이 붙고, 경신 전산에 등록된
# 납품 내역을 붙여넣을 '검증' 시트가 함께 온다. 붙여넣으면 리스트와 같은 순서의 줄끼리 품번·수량·LOT을 비교한다.
CHECK_SHEET = '검증'
CHECK_HEADERS = ['수주번호', '수주항번', '품번', '품명', '업체품번', '포장정보', '검사방법', '단위', '미납량', '예정수량',
                 '납품수량', '단가', '납품금액', '제조 LOT', '비고', '전체비고', 'BOX 수량', '봉지수량', '입하일자',
                 '송장번호', 'DeliverySeq', 'LifeTimeManager', '송장일자', '수입부품여부', '공급업체']   # 포털 칸 순서, B열부터
CHECK_ENTRY_HEADERS = ('예정수량', '제조 LOT', '비고')                 # 포털에서 직접 넣는 칸 → 옅은 노란색
CHECK_NUMBER_FORMATS = {'미납량': '#,##0', '예정수량': '#,##0', '납품수량': '#,##0', '단가': '#,##0.0000',
                        '납품금액': '#,##0', 'BOX 수량': '#,##0', '봉지수량': '#,##0'}
# 대조 칸 한 쌍: (제목, 리스트에서 비교할 열 번호, '검증' 시트에서 가져올 머리글, 비교 방법)
CHECK_PAIRS = (('품번', 1, '업체품번', 'text'), ('수량', 4, '예정수량', 'number'), ('LOT', 9, '제조 LOT', 'text'))
CHECK_NOTE = ("'검증' 시트의 머리글 아래(B2 칸)부터 경신 전산에 등록된 납품 내역을 붙여넣으면, 오른쪽 칸에 리스트와 같은 순서의 "
              "줄끼리 품번·수량·LOT을 비교한 결과(일치/불일치)가 나옵니다.")


def _tag_text(line):
    if line['first_article']:
        return '초물'
    if line['tag_order']:
        return f"초물 표식 {line['tag_order']}/{FIRST_ARTICLE_LOTS}"
    return '이상없음'


def _write_list_form(sheet, ship_date, ship, more_notes=()):
    """출하리스트를 엑셀 양식 그대로 쓴다: 제목, 빨간 머리글, 계산 칸 회색, 샘플제출 필요·초물은 분홍, 수량 칸은 도착처 색."""
    sheet.title = '출하리스트'
    side = Side(style='thin', color='000000')
    box = Border(left=side, right=side, top=side, bottom=side)
    center = Alignment(horizontal='center', vertical='center')
    body = Font(name='맑은 고딕', size=10)
    gray = PatternFill('solid', fgColor='F2F2F2')
    alert_fill, alert_font = PatternFill('solid', fgColor='FFC7CE'), Font(name='맑은 고딕', size=10, color='9C0006')

    sheet.merge_cells(start_row=1, start_column=1, end_row=1, end_column=len(LIST_HEADERS))
    title = sheet.cell(1, 1, f'{CUSTOMER} 출하리스트')
    title.font, title.alignment = Font(name='맑은 고딕', size=18, bold=True), center
    sheet.row_dimensions[1].height = 30.75
    for column, text in enumerate(LIST_HEADERS, 1):
        cell = sheet.cell(2, column, text)
        cell.font = Font(name='맑은 고딕', size=11, bold=True, color='FFFFFF')
        cell.fill = PatternFill('solid', fgColor='C00000')
        cell.alignment = Alignment(horizontal='center', vertical='center', wrap_text=True)
        cell.border = box
        sheet.column_dimensions[get_column_letter(column)].width = LIST_WIDTHS[column - 1]
    sheet.row_dimensions[2].height = 36.75

    lines = ship['lines']
    row_count = max(LIST_FORM_ROWS, len(lines))
    for index in range(row_count):
        row_no = index + 3
        line = lines[index] if index < len(lines) else None
        values = [None] * len(LIST_HEADERS)
        if line:
            values = [line['row'].part_no, line['row'].lot_date, '샘플제출 필요' if line['new_lot'] else '샘플제출 완료',
                      line['row'].quantity, line['boxes'], line['serial_start'], line['serial_end'], _tag_text(line),
                      line['lot_text']]
        sheet.row_dimensions[row_no].height = 30.75
        for column, value in enumerate(values, 1):
            cell = sheet.cell(row_no, column, value)
            cell.font, cell.alignment, cell.border = body, center, box
            if column in LIST_CALC_COLUMNS:
                cell.fill = gray
            if column in (1, 3, 8, 9) and value is not None:
                cell.data_type = 's'                    # '='로 시작해도 수식이 아니라 글자로 둔다
            elif column == 2:
                cell.number_format = 'yyyy-mm-dd'
            elif column in (4, 5):
                cell.number_format = LIST_NUMBER
            elif column in (6, 7):
                cell.number_format = '0'
        if line:
            if line['new_lot']:
                sheet.cell(row_no, 3).fill, sheet.cell(row_no, 3).font = alert_fill, alert_font
            if line['tag_order']:
                sheet.cell(row_no, 8).fill, sheet.cell(row_no, 8).font = alert_fill, alert_font
            color = DESTINATION_FILLS.get(line['row'].destination)
            if color:
                sheet.cell(row_no, 4).fill = PatternFill('solid', fgColor=color)

    # 양식 밖(표 아래)에 참고 줄: 출하일·색 뜻·선입선출 경고
    note_font = Font(name='맑은 고딕', size=9, color='595959')
    notes = [f'출하일 {ship_date:%Y-%m-%d} · 수량 칸 색: 녹색 = 송도공장, 주황색 = 베트남, 색 없음 = 사외창고']
    for line in lines:
        if line['fifo_lot']:
            notes.append(f"선입선출 경고: {line['row'].part_no} LOT {line['row'].lot_date:%Y-%m-%d} "
                         f"(더 늦은 LOT {line['fifo_lot']:%Y-%m-%d}이 이미 출하됨)")
    notes.extend(more_notes)
    for offset, text in enumerate(notes):
        cell = sheet.cell(row_count + 4 + offset, 1, text)
        cell.font = note_font
        cell.data_type = 's'
    sheet.page_setup.orientation = 'portrait'
    sheet.page_setup.fitToWidth, sheet.page_setup.fitToHeight = 1, 0
    sheet.sheet_properties.pageSetUpPr = PageSetupProperties(fitToPage=True)
    sheet.print_area = f'A1:{get_column_letter(len(LIST_HEADERS))}{max(len(lines), 18) + 2}'
    return row_count + 2                                # 표의 마지막 줄 번호


def _add_check_block(sheet, last_row):
    """출하리스트 오른쪽에 대조 칸(품번·수량·LOT)을 붙인다. 리스트 n번째 줄을 '검증' 시트의 n번째 자료 줄과 비교한다."""
    side = Side(style='thin', color='000000')
    box = Border(left=side, right=side, top=side, bottom=side)
    center = Alignment(horizontal='center', vertical='center', wrap_text=True)
    body = Font(name='맑은 고딕', size=10)
    taken = PatternFill('solid', fgColor='747474')          # '검증' 시트에서 가져온 값 칸 (쓰던 양식의 짙은 회색)
    first = len(LIST_HEADERS) + 3                           # 리스트와 좁은 두 칸을 띄운다
    sheet.column_dimensions[get_column_letter(first - 2)].width = 4.29
    sheet.column_dimensions[get_column_letter(first - 1)].width = 5
    sheet.column_dimensions[get_column_letter(first)].width = 18.57
    alert = CellIsRule(operator='equal', formula=['"불일치"'], font=Font(color='9C0006'),
                       fill=PatternFill(start_color='FFC7CE', end_color='FFC7CE', fill_type='solid'))
    for index, (title, list_column, header, kind) in enumerate(CHECK_PAIRS):
        value_column = first + index * 2
        value, result = get_column_letter(value_column), get_column_letter(value_column + 1)
        mine = get_column_letter(list_column)
        source = get_column_letter(CHECK_HEADERS.index(header) + 2)
        sheet.merge_cells(start_row=2, start_column=value_column, end_row=2, end_column=value_column + 1)
        for column in (value_column, value_column + 1):
            cell = sheet.cell(2, column, title if column == value_column else None)
            cell.font = Font(name='맑은 고딕', size=11, bold=True, color='FFFFFF')
            cell.fill, cell.alignment, cell.border = PatternFill('solid', fgColor='C00000'), center, box
        for row_no in range(3, last_row + 1):
            there = f'{CHECK_SHEET}!{source}{row_no - 1}'
            same = (f'IFERROR(${value}{row_no}*1={mine}{row_no}*1,FALSE)' if kind == 'number'
                    else f'${value}{row_no}&""={mine}{row_no}&""')      # LOT·품번은 숫자로 붙여넣어져도 글자로 비교
            taken_cell = sheet.cell(row_no, value_column, f'=IF({there}="","미입력",{there})')
            result_cell = sheet.cell(row_no, value_column + 1,
                                     f'=IF(${value}{row_no}="미입력","",'
                                     f'IF({mine}{row_no}="","불일치",IF({same},"일치","불일치")))')
            for cell in (taken_cell, result_cell):
                cell.font, cell.alignment, cell.border = body, center, box
            taken_cell.fill = taken
            if kind == 'number':
                taken_cell.number_format = '#,##0'
        sheet.conditional_formatting.add(f'{result}3:{result}{last_row}', alert)


def _write_check_sheet(workbook, row_count):
    """경신 전산(포털)의 납품 내역을 붙여넣는 '검증' 시트. 머리글은 포털 파일과 같은 순서로 B열부터 둔다."""
    sheet = workbook.create_sheet(CHECK_SHEET)
    head_font, body_font = Font(name='Microsoft Sans Serif', size=8.25, bold=True), Font(name='Arial', size=10)
    middle = Alignment(horizontal='center', vertical='center', wrap_text=True)
    sheet.column_dimensions['A'].width = 0.86
    sheet.row_dimensions[1].height = 54.95
    for column, text in enumerate(CHECK_HEADERS, 2):
        cell = sheet.cell(1, column, text)
        cell.font, cell.alignment = head_font, middle
        cell.fill = PatternFill('solid', fgColor='FFFFE0' if text in CHECK_ENTRY_HEADERS else 'F5F5F5')
        number_format = CHECK_NUMBER_FORMATS.get(text)
        for row_no in range(2, row_count + 2):
            body = sheet.cell(row_no, column)
            body.font = body_font
            if number_format:
                body.number_format = number_format
            else:
                body.alignment = Alignment(horizontal='left', vertical='center')
    sheet.column_dimensions[get_column_letter(CHECK_HEADERS.index('업체품번') + 2)].width = 14.14
    # 붙여넣은 자료의 송장일자를 한눈에 (쓰던 양식의 노란 칸)
    last = len(CHECK_HEADERS) + 3
    day = get_column_letter(CHECK_HEADERS.index('송장일자') + 2)
    sheet.column_dimensions[get_column_letter(last - 1)].width = 2.43
    sheet.column_dimensions[get_column_letter(last)].width = 15.86
    cell = sheet.cell(1, last, f'=IF({day}2="","",{day}2)')
    cell.font, cell.alignment = Font(name='Arial', size=10, bold=True, color='FF0000'), middle
    cell.fill = PatternFill('solid', fgColor='FFFF00')
    return sheet


@wms_permission_required(VIEW, EDIT)
def customer_shipping_excel(request):
    items = _items()
    last_invoice = CustomerShipRecord.objects.filter(customer=CUSTOMER).aggregate(d=Max('invoice_date'))['d']
    workbook = openpyxl.Workbook()
    sheet = workbook.active
    if request.GET.get('tab') == 'list':
        ship_date = _day(request.GET.get('date')) or timezone.localdate()
        ship = shipping_list(ship_date, items)
        if request.GET.get('form') == 'check':          # 검증 양식: 리스트 + 대조 칸 + '검증' 시트
            last_row = _write_list_form(sheet, ship_date, ship, more_notes=[CHECK_NOTE])
            _add_check_block(sheet, last_row)
            _write_check_sheet(workbook, last_row - 2)
            return _sheet_response(workbook, f'{CUSTOMER}_출하리스트_검증양식_{ship_date:%Y%m%d}.xlsx',
                                   text_number_cells=f'I3:I{last_row}')
        last_row = _write_list_form(sheet, ship_date, ship)
        return _sheet_response(workbook, f'{CUSTOMER}_출하리스트_{ship_date:%Y%m%d}.xlsx',
                               text_number_cells=f'I3:I{last_row}')
    if request.GET.get('tab') == 'backlog':             # 전개용: 그날 출하 계획을 도착처·파렛트별로 묶은 현장용 표
        from .shipping_spread import spread_sections, write_spread_sheet
        ship_date = _day(request.GET.get('date')) or timezone.localdate()
        write_spread_sheet(sheet, ship_date, spread_sections(ship_date, items))
        return _sheet_response(workbook, f'{CUSTOMER}_출하리스트_전개용_{ship_date:%Y%m%d}.xlsx')
    if request.GET.get('tab') == 'status':
        month, view, _only, matrix = _matrix_from_request(request, items, last_invoice)
        sheet.title = '출하현황'
        pattern = '%Y-%m' if view == 'month' else '%m/%d'
        headers = ['구분', '고객 품번', '진영 품번', '품명', '합계'] + [c.strftime(pattern) for c in matrix['columns']]
        rows = [[(row['item'].group if row['item'] else ''),
                 (row['item'].customer_part_no if row['item'] else row['part_no']), row['part_no'],
                 (row['item'].part_name if row['item'] else '(기준정보 없음)'), row['total']] + row['cells']
                for row in matrix['rows']]
        rows.append(['', '', '', '합계', matrix['grand_total']] + matrix['totals'])
        _write_table(sheet, headers, rows, {1, 2, 3, 4}, [10, 16, 16, 38, 13] + [10] * len(matrix['columns']))
        for cell in sheet[sheet.max_row]:
            cell.font = Font(bold=True)
        sheet.freeze_panes = 'F2'
        label = month.strftime('%Y-%m') + ('_월별' if view == 'month' else '')
        if view == 'range':
            label = f"{matrix['first']:%Y%m%d}-{matrix['last']:%Y%m%d}"
        return _sheet_response(workbook, f'{CUSTOMER}_출하현황_{label}.xlsx')
    if request.GET.get('tab') == 'history':
        from .shipping_history import HEADERS, WIDTHS, history_query, history_sheet_rows
        query = history_query(request)
        if query is None:
            return _back('info')
        sheet.title = '출하이력'
        _write_table(sheet, HEADERS, history_sheet_rows(items, query), {2, 3, 4, 10, 11, 12}, WIDTHS)
        label = '_'.join(str(part) for part in (query['part'], f"{query['first']:%Y%m%d}" if query['first'] else '',
                                                f"{query['last']:%Y%m%d}" if query['last'] else '') if part)
        return _sheet_response(workbook, f'{CUSTOMER}_출하이력_{label}.xlsx')
    summary, _unknown = shipping_summary(items)
    sheet.title = '출하정보'
    headers = ['구분', '고객 품번', '진영 품번', '품명', '박스 포장수량', '누적 출하수량', '최종 LOT',
               '최종 LOT 출하 합계', '최종 시리얼', '최종 송장일', '초물 LOT', '초물 이후 LOT 수', '초물 표식 남은 횟수']
    rows = [[row['item'].group, row['item'].customer_part_no, row['item'].part_no, row['item'].part_name,
             row['item'].box_qty, row['total'], row['last_lot'], row['last_lot_qty'], row['last_serial'],
             row['last_invoice'], row['first_lot'], row['lots_since'], row['tag_left']] for row in summary]
    _write_table(sheet, headers, rows, {1, 2, 3, 4}, [10, 16, 16, 38, 13, 15, 12, 17, 11, 12, 12, 15, 17])
    return _sheet_response(workbook, f'{CUSTOMER}_출하정보_{timezone.localdate():%Y%m%d}.xlsx')
