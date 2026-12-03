"""ERP 주거래처와 SCM 연결 업체가 다른 품목 (2026-12-03).

SCM의 연결 업체는 최근 입고 업체를 우선한다. 업체가 이관되어도(예: 송현테크 → 세영산업) ERP 품목등록의
주거래처는 사람이 고치기 전까지 옛 업체로 남고, 화면에서 등록한 품목은 ERP API로 고칠 수 없다(오류 24013).
그래서 다른 품목을 안내하고, ERP에서 고칠 목록을 엑셀로 내려준다.
"""
import io
import urllib.parse

import openpyxl
from django.contrib.auth.decorators import login_required
from django.db.models import F
from django.http import HttpResponse
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side

from .models import Part
from .views import menu_permission_required

def mismatched_parts():
    """입고 이력으로 연결된 품목 중 ERP 주거래처가 다른 업체로 등록된 것.

    ERP에 주거래처를 아예 넣지 않은 품목은 뺀다. 2026-12-03 운영에서 1,157건 중 1,039건이 그런 품목이라
    정작 고쳐야 할 이관 품목 118건이 묻혔다.
    """
    return (Part.objects.select_related('vendor', 'erp_main_vendor')
            .exclude(incoming_vendor_date='').filter(vendor__isnull=False, erp_main_vendor__isnull=False)
            .exclude(erp_main_vendor=F('vendor')))


def mismatch_count():
    return mismatched_parts().count()


def _date(text):
    return f'{text[:4]}-{text[4:6]}-{text[6:8]}' if len(text) == 8 else text


@login_required
@menu_permission_required('can_access_scm_admin')
def export(request):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = 'ERP 주거래처 다른 품목'
    fill = PatternFill(start_color='2E7D32', end_color='2E7D32', fill_type='solid')
    font = Font(color='FFFFFF', bold=True)
    thin = Side(style='thin')
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    headers = ['품번', '품명', '품목군', 'SCM 연결 업체(최근 입고)', '업체 ERP코드', 'ERP 주거래처', '주거래처 ERP코드', '최근 입고일']
    widths = [18, 35, 22, 26, 14, 26, 16, 13]
    for col, (name, width) in enumerate(zip(headers, widths), 1):
        cell = ws.cell(row=1, column=col, value=name)
        cell.fill, cell.font, cell.border = fill, font, border
        cell.alignment = Alignment(horizontal='center', vertical='center')
        ws.column_dimensions[openpyxl.utils.get_column_letter(col)].width = width
    ws.row_dimensions[1].height = 22
    for row, part in enumerate(mismatched_parts().order_by('vendor__name', 'part_no'), 2):
        erp = part.erp_main_vendor
        values = [part.part_no, part.part_name, part.part_group or '', part.vendor.name, part.vendor.erp_code or '',
                  erp.name, erp.erp_code or '', _date(part.incoming_vendor_date)]
        for col, value in enumerate(values, 1):
            cell = ws.cell(row=row, column=col, value=value)
            cell.border = border
            cell.alignment = Alignment(vertical='center')
    ws.freeze_panes = 'A2'
    buf = io.BytesIO()
    wb.save(buf)
    response = HttpResponse(buf.getvalue(), content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    response['Content-Disposition'] = "attachment; filename*=UTF-8''" + urllib.parse.quote('ERP주거래처_다른품목.xlsx')
    return response
