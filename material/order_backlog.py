"""경신출하관리의 발주 잔량: 고객(경신) 포털의 발주 미납 현황을 매일 올려 두고, 품목마다 얼마(몇 박스)가 남았는지 보여 준다.

엑셀 '경신 납품리스트 (데일리)' 파일을 대신한다 (2026-12-15 사용자 파일 확인):
  - 발주 잔량 = 발주미납현황에서 업체품번(진영 품번)이 같은 줄의 미납량 합계
  - 박스 수 = 잔량 ÷ 기준정보의 박스 포장수량
  - 남은 수량 = 발주 잔량 - 올린 날부터 출하하는 수량 (날짜·품목마다 출하리스트가 있으면 그 수량, 없으면 출하 계획의 수량)
이 표에서 품목마다 그날 보낼 박스 수·파렛트 번호를 넣어 출하 계획을 세우고, 전개용 표로 뽑아 현장에 준다 (shipping_spread).
엑셀의 주차별 나누기는 옮기지 않았다.
올릴 때마다 앞서 올린 내용을 통째로 바꾼다 (포털의 그날 현황이 기준). 조회·계산 전용이라 재고는 바꾸지 않는다.
포털 파일의 단가는 읽지 않는다.
"""
from collections import defaultdict

import openpyxl
from django.contrib import messages
from django.db import transaction
from django.db.models import Sum
from django.utils import timezone
from django.views.decorators.http import require_POST

from orders.decorators import wms_permission_required
from .customer_shipping import (CUSTOMER, EDIT, MAX_PASTE_CHARS, MAX_UPLOAD_BYTES, PASTE_NAME, _back, _day, _int,
                                _norm, _padded, _text, read_pasted_table)
from .models import CustomerBacklogRow, CustomerBacklogUpload, CustomerShipListRow, CustomerShipPlanRow

SOURCE_SHEETS = ('발주미납현황2', '발주미납현황')      # 데일리 엑셀 파일을 올리면 이 시트를 먼저 본다
OVERSEAS_WORD = '베트남'                              # 전체비고에 이 글자가 있으면 해외(베트남)로 나갈 발주

# 포털 파일 머리글(공백 제거·소문자) → 저장 칸
HEADER_FIELDS = {
    '수주번호': 'order_no', '수주항번': 'order_line', '품번': 'customer_part_no', '품명': 'part_name',
    '업체품번': 'part_no', '수주량': 'order_qty', '미납량': 'open_qty', '입고요청일': 'due_date',
    '전체비고': 'order_remark',
}
REQUIRED_FIELDS = ('order_no', 'customer_part_no', 'part_no', 'open_qty', 'due_date')


# ---------------------------------------------------------------------------
# 파일 읽기
# ---------------------------------------------------------------------------
def _find_table(workbook):
    """발주 미납 표가 있는 시트, 머리글 줄 번호, 열 위치를 찾는다."""
    names = workbook.sheetnames
    first = [name for wanted in SOURCE_SHEETS for name in names if name == wanted]
    for name in first + [name for name in names if name not in first]:
        sheet = workbook[name]
        for row_no, row in enumerate(sheet.iter_rows(min_row=1, max_row=15, values_only=True), 1):
            columns = {}
            for index, cell in enumerate(row):
                field = HEADER_FIELDS.get(_norm(cell))
                if field and field not in columns:
                    columns[field] = index
            if all(field in columns for field in REQUIRED_FIELDS):
                return sheet, row_no, columns
    return None, None, None


def read_backlog_rows(workbook):
    """발주 미납 줄을 읽는다. (시트 이름, 줄 목록, 읽지 못한 줄 번호 목록)"""
    sheet, header_row, columns = _find_table(workbook)
    if sheet is None:
        raise ValueError('발주 미납 표를 찾지 못했습니다. 수주번호·품번·업체품번·미납량·입고요청일 머리글이 있는 '
                         '파일인지 확인해 주세요.')
    rows, problems = [], []
    for row_no, row in enumerate(sheet.iter_rows(min_row=header_row + 1, values_only=True), header_row + 1):
        def cell(field):
            index = columns.get(field)
            return row[index] if index is not None and index < len(row) else None

        order_no, part = _text(cell('order_no'), 30), _text(cell('customer_part_no'), 50)
        if not order_no and not part:
            continue                                    # 빈 줄
        quantity, due_date = _int(cell('open_qty')), _day(cell('due_date'))
        if not order_no or not part or quantity is None or quantity < 0 or due_date is None:
            problems.append(row_no)
            continue
        rows.append({
            'order_no': order_no, 'order_line': _padded(cell('order_line'), 5) or '',
            'customer_part_no': part, 'part_no': _text(cell('part_no'), 50) or part,
            'part_name': _text(cell('part_name'), 200),
            'order_qty': _int(cell('order_qty')) or 0, 'open_qty': quantity, 'due_date': due_date,
            'order_remark': _text(cell('order_remark'), 200),
        })
    return sheet.title, rows, problems


# ---------------------------------------------------------------------------
# 저장
# ---------------------------------------------------------------------------
@transaction.atomic
def save_backlog(rows, file_name, user):
    """오늘 현황으로 바꿔 넣는다. 앞서 올린 내용은 지운다 (포털의 그날 현황 한 벌만 둔다)."""
    CustomerBacklogUpload.objects.filter(customer=CUSTOMER).delete()
    upload = CustomerBacklogUpload.objects.create(customer=CUSTOMER, file_name=file_name[:200], uploaded_by=user,
                                                  row_count=len(rows))
    CustomerBacklogRow.objects.bulk_create([CustomerBacklogRow(upload=upload, **row) for row in rows])
    return upload


# ---------------------------------------------------------------------------
# 계산
# ---------------------------------------------------------------------------
def _boxes(quantity, box_qty):
    """수량이 몇 박스인지. 딱 떨어지면 정수, 아니면 소수 한 자리. 박스 포장수량을 모르면 None."""
    if not box_qty:
        return None
    boxes = quantity / box_qty
    return int(boxes) if boxes == int(boxes) else round(boxes, 1)


def latest_upload():
    return CustomerBacklogUpload.objects.filter(customer=CUSTOMER).select_related('uploaded_by').first()


def planned_since(upload, items):
    """발주 미납 현황을 올린 날부터 출하하는 수량 {진영 품번: 수량}.

    날짜·품목마다 출하리스트가 있으면 그 수량을, 아직 없으면 출하 계획(박스 수 × 박스 포장수량)을 센다.
    계획을 세운 뒤 같은 날 출하리스트를 짜도 두 번 빠지지 않는다.
    """
    if upload is None:
        return {}
    since = timezone.localtime(upload.uploaded_at).date()
    box_qty = {item.part_no: item.box_qty for item in items}
    by_day = defaultdict(int)
    for ship_date, part_no, boxes in (CustomerShipPlanRow.objects.filter(customer=CUSTOMER, ship_date__gte=since)
                                      .values_list('ship_date', 'part_no', 'boxes')):
        by_day[(ship_date, part_no)] += boxes * box_qty.get(part_no, 0)
    for ship_date, part_no, total in (CustomerShipListRow.objects.filter(customer=CUSTOMER, ship_date__gte=since)
                                      .values_list('ship_date', 'part_no').annotate(total=Sum('quantity'))):
        by_day[(ship_date, part_no)] = total
    planned = defaultdict(int)
    for (_ship_date, part_no), quantity in by_day.items():
        planned[part_no] += quantity
    return dict(planned)


def backlog_status(items, word='', show_all=False, plan_date=None):
    """품목마다 발주 잔량·박스 수·납기별 내역·출하(계획) 수량·남은 수량, 그리고 plan_date의 출하 계획을 붙인 표.

    돌려주는 값: {'upload': 올린 기록(없으면 None), 'since': 올린 날, 'lines': [...], 'shown': 보이는 품목 수,
                 'open_qty'·'planned'·'left': 합계, 'unknown': 기준정보에 없는 품번들,
                 'parts': 검색 칸 목록에 쓸 품번들}
    남은 수량이 없는 품목은 show_all일 때만 보인다 (그날 계획이 있는 품목은 늘 보인다).
    순서는 기준정보에 놓인 순서 (쓰던 엑셀과 같다), 기준정보에 없는 품번은 맨 아래.
    줄의 'plans' = 그날 출하 계획 줄들, 'plan_lines' = 입력 칸에 그릴 줄(계획이 없으면 빈 줄 하나),
    'plan_boxes' = 그 품목의 계획 박스 합계. 결과의 'plan_boxes'·'plan_pallets' = 그날 계획 전체의 박스 합계·파렛트 수.
    """
    upload = latest_upload()
    result = {'upload': upload, 'since': None, 'lines': [], 'shown': 0, 'hidden': 0, 'open_qty': 0, 'planned': 0,
              'left': 0, 'unknown': [], 'parts': [], 'plan_count': 0, 'plan_boxes': 0, 'plan_pallets': 0}
    if upload is None:
        return result
    result['since'] = timezone.localtime(upload.uploaded_at).date()
    by_part = {item.part_no: item for item in items}
    planned = planned_since(upload, items)
    day_plan = defaultdict(list)
    if plan_date:
        for row in CustomerShipPlanRow.objects.filter(customer=CUSTOMER, ship_date=plan_date).order_by('id'):
            day_plan[row.part_no].append(row)
    order = {item.part_no: index for index, item in enumerate(items)}
    groups = defaultdict(list)
    for row in upload.rows.all():
        groups[row.part_no].append(row)
    word = (word or '').strip().upper()
    lines = []
    for part_no, rows in groups.items():
        item = by_part.get(part_no)
        name = (item.part_name if item else '') or rows[0].part_name
        customer_part_no = item.customer_part_no if item else rows[0].customer_part_no
        result['parts'].append({'code': part_no, 'also': customer_part_no if customer_part_no != part_no else '',
                                'name': name})
        if item is None:
            result['unknown'].append(part_no)
        if word and not any(word in (value or '').upper() for value in (part_no, customer_part_no, name)):
            continue
        open_qty = sum(row.open_qty for row in rows)
        box_qty = item.box_qty if item else 0
        dues = defaultdict(lambda: {'quantity': 0, 'overseas': False})
        for row in rows:
            if row.open_qty:
                entry = dues[row.due_date]
                entry['quantity'] += row.open_qty
                entry['overseas'] = entry['overseas'] or OVERSEAS_WORD in row.order_remark
        done = planned.get(part_no, 0)
        left = open_qty - done
        lines.append({
            'part_no': part_no, 'customer_part_no': customer_part_no, 'part_name': name, 'item': item,
            'box_qty': box_qty, 'open_qty': open_qty, 'open_boxes': _boxes(open_qty, box_qty),
            'planned': done, 'left': left, 'left_boxes': _boxes(left, box_qty),
            'dues': [{'date': day, 'quantity': entry['quantity'], 'boxes': _boxes(entry['quantity'], box_qty),
                      'overseas': entry['overseas']} for day, entry in sorted(dues.items())],
            'first_due': min(dues) if dues else None,
            'plans': day_plan.get(part_no, []), 'plan_lines': day_plan.get(part_no) or [None],
            'plan_boxes': sum(row.boxes for row in day_plan.get(part_no, [])),
        })
    result['hidden'] = sum(1 for line in lines if line['left'] <= 0 and not line['plans'])
    if not show_all:
        lines = [line for line in lines if line['left'] > 0 or line['plans']]
    lines.sort(key=lambda line: (order.get(line['part_no'], len(order)), line['part_no']))
    result['parts'].sort(key=lambda part: part['code'])
    result['unknown'].sort()
    result.update(lines=lines, shown=len(lines), open_qty=sum(line['open_qty'] for line in lines),
                  planned=sum(line['planned'] for line in lines), left=sum(line['left'] for line in lines),
                  plan_count=len(day_plan),
                  plan_boxes=sum(row.boxes for rows in day_plan.values() for row in rows),
                  plan_pallets=len({row.pallet_no for rows in day_plan.values() for row in rows if row.pallet_no}))
    return result


def left_by_part(items):
    """출하리스트 입력 칸의 안내에 쓸 값 {진영 품번: (남은 수량, 남은 박스 수)}. 올린 현황이 없으면 빈 값."""
    upload = latest_upload()
    if upload is None:
        return {}
    by_part = {item.part_no: item for item in items}
    planned = planned_since(upload, items)
    left = {}
    for part_no, total in upload.rows.values_list('part_no').annotate(total=Sum('open_qty')):
        remaining = total - planned.get(part_no, 0)
        item = by_part.get(part_no)
        left[part_no] = (remaining, _boxes(remaining, item.box_qty if item else 0))
    return left


# ---------------------------------------------------------------------------
# 화면 (탭 자체는 customer_shipping 화면이 그린다)
# ---------------------------------------------------------------------------
@require_POST
@wms_permission_required(EDIT)
def customer_backlog_upload(request):
    """발주 미납 현황 올리기: 포털의 발주 미납 현황을 파일이나 붙여넣기로 올린다. 앞서 올린 내용은 바뀐다."""
    def back():
        return _back('backlog')

    upload_file = request.FILES.get('file')
    pasted = request.POST.get('pasted') or ''
    by_paste = not upload_file and bool(pasted.strip())
    if upload_file and pasted.strip():
        messages.error(request, '파일과 붙여넣기 중 하나만 써 주세요. 둘 다 들어 있어서 올리지 않았습니다.')
        return back()
    if not upload_file and not by_paste:
        messages.error(request, '올릴 파일을 고르거나, 엑셀에서 복사한 내용을 붙여넣어 주세요.')
        return back()
    if by_paste:
        if len(pasted) > MAX_PASTE_CHARS:
            messages.error(request, '붙여넣은 내용이 너무 많습니다. 이만큼 많은 자료는 엑셀 파일로 올려 주세요.')
            return back()
        try:
            workbook = read_pasted_table(pasted)
        except ValueError as error:
            messages.error(request, str(error))
            return back()
        file_name = PASTE_NAME
    else:
        file_name = upload_file.name or ''
        if not file_name.lower().endswith(('.xlsx', '.xlsm')):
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
        sheet_name, rows, problems = read_backlog_rows(workbook)
    except ValueError as error:
        messages.error(request, '붙여넣은 내용에서 발주 미납 표를 찾지 못했습니다. 머리글 줄(수주번호·품번·업체품번·미납량·'
                                '입고요청일이 있는 줄)까지 함께 복사했는지 확인해 주세요.' if by_paste else str(error))
        return back()
    finally:
        workbook.close()
    if not rows:
        messages.error(request, '붙여넣은 내용에서 읽을 수 있는 발주 미납 줄이 없습니다. 머리글 아래의 자료 줄도 함께 '
                                '복사했는지 확인해 주세요.' if by_paste
                       else f"'{sheet_name}' 시트에서 읽을 수 있는 발주 미납 줄이 없습니다.")
        return back()
    save_backlog(rows, file_name, request.user)
    parts = len({row['part_no'] for row in rows})
    source = f'붙여넣은 {len(rows):,}줄' if by_paste else f"'{sheet_name}' 시트 {len(rows):,}줄"
    messages.success(request, f'{source}(품목 {parts:,}개)로 발주 잔량을 바꿨습니다. 미납량 합계 '
                              f'{sum(row["open_qty"] for row in rows):,}개.')
    if problems:
        shown = ', '.join(map(str, problems[:10])) + (' …' if len(problems) > 10 else '')
        where = '붙여넣은 내용의 줄 번호' if by_paste else '엑셀 줄 번호'
        messages.warning(request, f'읽지 못해 건너뛴 줄 {len(problems)}건 ({where}: {shown}). '
                                  '수주번호·품번·미납량·입고요청일 중 빈 칸이 있는 줄입니다.')
    return back()
