"""경신출하관리의 출하 계획과 전개용 출하리스트.

엑셀 '경신 납품리스트 (데일리)' 파일의 흐름을 대신한다 (2026-12-15 사용자 파일·설명 확인):
  1. 발주 잔량을 보고 품목마다 그날 보낼 박스 수와 파렛트 번호를 넣는다 (LOT은 아직 모른다) → 출하 계획
  2. 그것을 도착처·파렛트별 표로 뽑아 현장에 준다 → 전개용 출하리스트 (엑셀의 매크로 단추가 만들던 시트)
  3. 현장이 LOT 등을 적어 주면, 그것을 보고 출하리스트 탭에서 진짜 출하리스트를 짠다
출하 계획은 출하리스트와 따로 저장한다 (시리얼·라벨·선입선출과 이어지지 않는다).
한 품목을 여러 파렛트(또는 도착처)로 나눠 보낼 수 있어서, 품목마다 계획 줄을 여러 개 둘 수 있다.

전개용 표의 모양:
  - ■ 사외창고 / ■ 송도공장 두 묶음. 베트남으로 가는 줄은 송도공장 묶음에 넣고 오른쪽에 '베트남'이라고 적는다
  - 칸: 파렛트, 포장사양(기준정보의 박스 종류), 품번, 품명, SNP(박스 포장수량), 출하 박스수량
  - 파렛트 번호 순 (번호 없는 줄은 묶음의 맨 아래), 같은 파렛트 안에서는 기준정보에 놓인 순서
"""
from django.contrib import messages
from django.db import transaction
from django.views.decorators.http import require_POST
from openpyxl.cell.rich_text import CellRichText, TextBlock
from openpyxl.cell.text import InlineFont
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side

from orders.decorators import wms_permission_required
from .customer_shipping import CUSTOMER, DESTINATIONS, EDIT, _back, _day, _items, _whole
from .models import CustomerShipPlanRow

MAX_PALLET = 99
MAX_BOXES = 9999
SECTIONS = (('out', '사외창고', ('out',)), ('songdo', '송도공장', ('songdo', 'vietnam')))
HEADERS = ('파렛트', '포장사양', '품번', '품명', 'SNP', '출하 박스수량')
WIDTHS = {'A': 2.6, 'B': 8.6, 'C': 16.6, 'D': 15.6, 'E': 36.6, 'F': 10.6, 'G': 12.6, 'H': 10.6}
TITLE = '{customer} (커넥터) 출하 리스트'
TITLE_NOTE = '(송도는 초품라벨 부착 / 사외창고 및 해외출하품은 초품라벨 미부착)'
FONT_NAME = '맑은 고딕'
THIN = Side(style='thin')
BOX = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)
CENTER = Alignment(horizontal='center', vertical='center')
LEFT = Alignment(horizontal='left', vertical='center')


def _number(text, limit, label):
    """입력 칸의 숫자. 비우면 None, 1~limit가 아니면 ValueError."""
    text = (text or '').strip()
    if not text:
        return None
    number = _whole(text)
    if not number or number > limit:
        raise ValueError(f'{label}은(는) 1~{limit:,} 사이의 숫자로 넣어 주세요.')
    return number


def plan_rows(ship_date):
    """그날 출하 계획 {진영 품번: [계획 줄, ...]} (넣은 순서)."""
    plan = {}
    for row in CustomerShipPlanRow.objects.filter(customer=CUSTOMER, ship_date=ship_date).order_by('id'):
        plan.setdefault(row.part_no, []).append(row)
    return plan


@transaction.atomic
def save_plan(ship_date, entries, items, user):
    """그날 출하 계획을 화면에 넣은 대로 맞춘다. entries = [(품번, 박스 수 글자, 파렛트 글자, 도착처)]

    같은 품번이 여러 번 나오면 그만큼 줄을 둔다 (파렛트를 나눠 싣는 경우). 박스 수를 비운 줄은 없는 줄로 본다.
    화면에 있던 품목은 넣은 줄로 통째로 바꾸고, 화면에 없던 품목의 계획은 건드리지 않는다.
    하나라도 잘못 넣었으면 아무것도 저장하지 않는다 (ValueError). 돌려주는 값: (바뀐 품목 수, 계획에서 빠진 품목 수)
    """
    by_part = {item.part_no: item for item in items}
    have = plan_rows(ship_date)
    wanted = {}
    for part_no, boxes_text, pallet_text, destination in entries:
        item = by_part.get(part_no)
        if item is None:
            continue
        lines = wanted.setdefault(part_no, [])
        try:
            boxes = _number(boxes_text, MAX_BOXES, '박스 수')
            pallet = _number(pallet_text, MAX_PALLET, '파렛트 번호')
        except ValueError as error:
            raise ValueError(f'{part_no}: {error}')
        if boxes is None:
            if pallet is not None and part_no not in have:          # 있던 계획의 박스 수만 지운 것은 빼 달라는 뜻으로 본다
                raise ValueError(f'{part_no}: 파렛트 번호만 있고 박스 수가 없습니다. 박스 수를 넣어 주세요.')
            continue
        if not item.box_qty:
            raise ValueError(f'{part_no}: 박스 포장수량이 없어 계획을 넣을 수 없습니다. 기준정보에서 먼저 넣어 주세요.')
        lines.append((boxes, pallet, destination if destination in DESTINATIONS else item.destination))
    changed = removed = 0
    for part_no, lines in wanted.items():
        rows = have.get(part_no, [])
        if [(row.boxes, row.pallet_no, row.destination) for row in rows] == lines:
            continue
        for row in rows:
            row.delete()
        CustomerShipPlanRow.objects.bulk_create([
            CustomerShipPlanRow(customer=CUSTOMER, ship_date=ship_date, part_no=part_no, boxes=boxes, pallet_no=pallet,
                                destination=destination, updated_by=user) for boxes, pallet, destination in lines])
        if lines:
            changed += 1
        else:
            removed += 1
    return changed, removed


def spread_sections(ship_date, items):
    """그날 출하 계획을 전개용 표의 묶음으로 바꾼다. 같은 파렛트·같은 품번·같은 도착처의 줄은 박스 수를 더해 한 줄로 둔다.

    돌려주는 값: [{'key', 'name', 'boxes', 'rows': [{'pallet', 'box_type', 'part_no', 'part_name', 'box_qty', 'boxes',
                 'overseas'}]}]
    """
    order = {item.part_no: index for index, item in enumerate(items)}
    by_part = {item.part_no: item for item in items}
    plan = plan_rows(ship_date)
    sections = []
    for key, name, destinations in SECTIONS:
        found = {}
        for part_no, part_rows in plan.items():
            item = by_part.get(part_no)
            for row in part_rows:
                if row.destination not in destinations:
                    continue
                overseas = row.destination == 'vietnam'
                entry = found.setdefault((row.pallet_no, part_no, overseas), {
                    'pallet': row.pallet_no, 'part_no': part_no, 'overseas': overseas,
                    'box_type': item.box_type if item else '', 'part_name': item.part_name if item else '',
                    'box_qty': item.box_qty if item else 0, 'boxes': 0})
                entry['boxes'] += row.boxes
        rows = sorted(found.values(), key=lambda entry: (entry['pallet'] is None, entry['pallet'] or 0,
                                                         order.get(entry['part_no'], len(order)), entry['part_no'],
                                                         entry['overseas']))
        sections.append({'key': key, 'name': name, 'rows': rows, 'boxes': sum(entry['boxes'] for entry in rows)})
    return sections


def write_spread_sheet(sheet, ship_date, sections):
    """전개용 출하리스트를 시트에 쓴다 (엑셀 '출하리스트(전개용)' 시트와 같은 모양)."""
    sheet.title = '출하리스트(전개용)'
    for column, width in WIDTHS.items():
        sheet.column_dimensions[column].width = width
    sheet.merge_cells('B2:G2')
    title = sheet['B2']
    # 제목은 크게, 안내 글은 작게 (한 칸 안에서 글자 크기를 나눠야 안내 글이 칸 밖으로 잘리지 않는다)
    title.value = CellRichText(TextBlock(InlineFont(rFont=FONT_NAME, sz=20), TITLE.format(customer=CUSTOMER) + '\n'),
                               TextBlock(InlineFont(rFont=FONT_NAME, sz=11), TITLE_NOTE))
    title.font = Font(name=FONT_NAME, size=20)
    title.alignment = Alignment(horizontal='center', vertical='center', wrap_text=True)
    sheet.row_dimensions[2].height = 56
    day = sheet['G3']
    day.value = f'출하일 {ship_date:%Y-%m-%d}'
    day.font = Font(name=FONT_NAME, size=10)
    day.alignment = Alignment(horizontal='right', vertical='center')
    row_no = 4
    for section in sections:
        if not section['rows']:
            continue
        head = sheet.cell(row=row_no, column=2, value=f"■ {section['name']}")
        head.font = Font(name=FONT_NAME, size=12, bold=True)
        head.alignment = Alignment(vertical='center')
        sheet.row_dimensions[row_no].height = 17.25
        row_no += 1
        for column, text in enumerate(HEADERS, 2):
            cell = sheet.cell(row=row_no, column=column, value=text)
            cell.font = Font(name=FONT_NAME, size=11, bold=True)
            cell.fill = PatternFill('solid', fgColor='D9D9D9')
            cell.alignment, cell.border = CENTER, BOX
        row_no += 1
        for entry in section['rows']:
            values = (entry['pallet'], entry['box_type'], entry['part_no'], entry['part_name'],
                      entry['box_qty'] or None, entry['boxes'] or None)
            for column, value in enumerate(values, 2):
                cell = sheet.cell(row=row_no, column=column, value=value)
                cell.font = Font(name=FONT_NAME, size=10)
                cell.alignment = LEFT if column == 5 else CENTER
                cell.border = BOX
                if column in (3, 4, 5) and value is not None:
                    cell.data_type = 's'                              # '='로 시작해도 글자로 둔다
                if column in (6, 7):
                    cell.number_format = '#,##0'
            if entry['overseas']:
                mark = sheet.cell(row=row_no, column=8, value='베트남')
                mark.font = Font(name=FONT_NAME, size=11, bold=True, color='FF0000')
                mark.alignment = Alignment(vertical='center')
            row_no += 1
    sheet.page_setup.orientation = 'portrait'
    sheet.page_setup.fitToWidth, sheet.page_setup.fitToHeight = 1, 0
    sheet.sheet_properties.pageSetUpPr.fitToPage = True
    sheet.print_area = f'A1:H{max(row_no - 1, 4)}'
    return row_no - 1


@require_POST
@wms_permission_required(EDIT)
def customer_shipping_plan_save(request):
    """출하 계획 저장: 발주 잔량 표에 넣은 박스 수·파렛트 번호·도착처를 그날 계획으로 저장한다."""
    ship_date = _day(request.POST.get('ship_date'))
    if ship_date is None:
        messages.error(request, '출하일을 확인해 주세요.')
        return _back('backlog')
    keep = {'date': ship_date.isoformat()}
    if request.POST.get('all') == '1':
        keep['all'] = '1'
    if (request.POST.get('q') or '').strip():
        keep['q'] = request.POST.get('q').strip()[:50]
    entries = list(zip(request.POST.getlist('part_no'), request.POST.getlist('boxes'),
                       request.POST.getlist('pallet_no'), request.POST.getlist('destination')))
    try:
        saved, removed = save_plan(ship_date, entries, _items(), request.user)
    except ValueError as error:
        messages.error(request, f'{error} 저장하지 않았습니다.')
        return _back('backlog', **keep)
    if saved or removed:
        total = len(plan_rows(ship_date))
        messages.success(request, f'{ship_date:%Y-%m-%d} 출하 계획을 저장했습니다 (넣거나 고친 품목 {saved}개, 뺀 품목 {removed}개, '
                                  f'지금 {total}개 품목). [전개용 받기]로 현장에 줄 표를 받을 수 있습니다.')
    else:
        messages.info(request, '바뀐 내용이 없습니다.')
    return _back('backlog', **keep)
