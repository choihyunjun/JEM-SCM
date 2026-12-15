"""경신출하관리의 전개용 출하리스트: 그날 출하리스트를 도착처별·파렛트별로 정리한 공유용 표.

엑셀 '경신 납품리스트 (데일리)' 파일의 '출하리스트(전개용)' 시트와 그 시트를 만들어 주던 매크로 단추를 대신한다
(2026-12-15 사용자 파일의 모양 확인):
  - ■ 사외창고 / ■ 송도공장 두 묶음. 베트남으로 가는 줄은 송도공장 묶음에 넣고 오른쪽에 '베트남'이라고 적는다
  - 칸: 파렛트, 포장사양(기준정보의 박스 종류), 품번, 품명, SNP(박스 포장수량), 출하 박스수량
  - 출하리스트는 LOT마다 줄이 나뉘지만, 여기서는 같은 파렛트·같은 품번이면 박스 수를 더해 한 줄로 보여 준다
파렛트 번호는 출하리스트 줄마다 넣는 값이다 (비워 둘 수 있고, 비운 줄은 묶음의 맨 아래에 나온다).
"""
from django.contrib import messages
from django.shortcuts import get_object_or_404
from django.views.decorators.http import require_POST
from openpyxl.cell.rich_text import CellRichText, TextBlock
from openpyxl.cell.text import InlineFont
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side

from orders.decorators import wms_permission_required
from .customer_shipping import CUSTOMER, EDIT, _back, _whole
from .models import CustomerShipListRow

MAX_PALLET = 99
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


def parse_pallet(text):
    """입력 칸의 파렛트 번호. 비우면 None, 1~99가 아니면 ValueError."""
    text = (text or '').strip()
    if not text:
        return None
    number = _whole(text)
    if not number or number > MAX_PALLET:
        raise ValueError(f'파렛트 번호는 1~{MAX_PALLET} 사이의 숫자로 넣어 주세요.')
    return number


def spread_sections(ship):
    """출하리스트(shipping_list의 결과)를 전개용 표의 묶음으로 바꾼다.

    돌려주는 값: [{'key', 'name', 'rows': [{'pallet', 'box_type', 'part_no', 'part_name', 'box_qty', 'boxes', 'overseas'}]}]
    한 묶음 안에서는 파렛트 번호 순(번호 없는 줄은 맨 아래), 같은 파렛트 안에서는 출하리스트에 놓인 순서.
    """
    sections = []
    for key, name, destinations in SECTIONS:
        found = {}
        for order, line in enumerate(ship['lines']):
            row, item = line['row'], line['item']
            if row.destination not in destinations:
                continue
            overseas = row.destination == 'vietnam'
            entry = found.setdefault((row.pallet_no, row.part_no, overseas), {
                'pallet': row.pallet_no, 'part_no': row.part_no, 'overseas': overseas, 'order': order,
                'box_type': item.box_type if item else '', 'part_name': item.part_name if item else '',
                'box_qty': item.box_qty if item else 0, 'boxes': 0,
            })
            entry['boxes'] += line['boxes'] or 0
        rows = sorted(found.values(), key=lambda entry: (entry['pallet'] is None, entry['pallet'] or 0, entry['order']))
        sections.append({'key': key, 'name': name, 'rows': rows,
                         'boxes': sum(entry['boxes'] for entry in rows)})
    return sections


def write_spread_sheet(sheet, ship_date, ship):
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
    for section in spread_sections(ship):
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
                if column in (3, 4, 5):
                    cell.data_type = 's' if value is not None else cell.data_type     # '='로 시작해도 글자로 둔다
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
def customer_shipping_list_pallet(request, row_id):
    """출하리스트 한 줄의 파렛트 번호를 고친다. 수량·LOT·시리얼과 무관해서 라벨을 발행한 줄도 고칠 수 있다."""
    row = get_object_or_404(CustomerShipListRow, pk=row_id, customer=CUSTOMER)

    def back():
        return _back('list', date=row.ship_date.isoformat())

    from .shipping_close import closed_state
    if closed_state(row.ship_date):
        messages.error(request, f'{row.ship_date:%Y-%m-%d} 출하리스트는 마감되어 고칠 수 없습니다. '
                                '고치려면 먼저 [마감 해제]를 눌러 주세요.')
        return back()
    try:
        pallet = parse_pallet(request.POST.get('pallet_no'))
    except ValueError as error:
        messages.error(request, str(error))
        return back()
    if pallet != row.pallet_no:
        row.pallet_no = pallet
        row.save(update_fields=['pallet_no'])
        messages.success(request, f'{row.part_no} · LOT {row.lot_date:%Y-%m-%d} 줄의 파렛트 번호를 '
                                  f'{pallet if pallet else "비움"}(으)로 바꿨습니다.')
    return back()
