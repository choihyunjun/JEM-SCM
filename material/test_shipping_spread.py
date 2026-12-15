"""출하 계획과 전개용 출하리스트: 발주 잔량 표에서 박스 수·파렛트 넣기, 도착처·파렛트별로 묶은 엑셀, 남은 수량 계산."""
from datetime import date, timedelta
from io import BytesIO
from urllib.parse import quote

import openpyxl
from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .customer_shipping import _items
from .models import CustomerShipItem, CustomerShipListRow, CustomerShipPlanRow
from .order_backlog import backlog_status, save_backlog
from .shipping_spread import spread_sections

DAY = date(2026, 12, 4)


class ShippingPlanTests(TestCase):
    def setUp(self):
        self.editor = User.objects.create(username='plan-editor')
        self.editor.profile.can_wms_customer_ship_edit = True
        self.editor.profile.save()
        self.client.force_login(self.editor)
        for order, (part_no, name, box, box_type, destination) in enumerate((
                ('5061-0239', 'JOINT CAP', 8000, 'KCB-13호', 'out'), ('CKC1C-00200', 'RR COVER', 900, 'KCB-10호', 'out'),
                ('5161-0251', 'DOOR 22M TPA', 10000, 'KCB-06호', 'songdo'), ('NOBOX', '포장수량 없음', 0, '', 'out'))):
            CustomerShipItem.objects.create(customer_part_no=part_no, part_no=part_no, part_name=name, box_qty=box,
                                            box_type=box_type, destination=destination, sort_order=order)
        self.url = reverse('material:customer_shipping_plan_save')

    def save(self, *entries, day=DAY):
        """entries = (품번, 박스 수, 파렛트, 도착처)"""
        data = {'ship_date': day.isoformat(), 'part_no': [e[0] for e in entries], 'boxes': [e[1] for e in entries],
                'pallet_no': [e[2] for e in entries], 'destination': [e[3] for e in entries]}
        return self.client.post(self.url, data, follow=True)

    def plan(self, day=DAY):
        found = {}
        for row in CustomerShipPlanRow.objects.filter(ship_date=day).order_by('id'):
            found.setdefault(row.part_no, []).append((row.boxes, row.pallet_no, row.destination))
        return {part_no: lines[0] if len(lines) == 1 else lines for part_no, lines in found.items()}

    def test_plan_is_saved_changed_and_removed_from_the_backlog_table(self):
        self.save(('5061-0239', '20', '1', 'out'), ('CKC1C-00200', '', '', 'out'), ('5161-0251', '3', '', 'vietnam'))
        self.assertEqual(self.plan(), {'5061-0239': (20, 1, 'out'), '5161-0251': (3, None, 'vietnam')})
        self.save(('5061-0239', '', '1', 'out'), ('5161-0251', '5', '3', 'songdo'))       # 박스 수를 비우면 계획에서 뺀다
        self.assertEqual(self.plan(), {'5161-0251': (5, 3, 'songdo')})
        self.assertFalse(CustomerShipListRow.objects.exists())          # 출하리스트는 건드리지 않는다

    def test_one_part_can_be_split_over_pallets_and_destinations(self):
        self.save(('5061-0239', '12', '1', 'out'), ('5061-0239', '8', '2', 'out'), ('5061-0239', '', '', 'out'),
                  ('5161-0251', '3', '3', 'vietnam'), ('5161-0251', '2', '3', 'songdo'), ('5161-0251', '1', '3', 'songdo'))
        self.assertEqual(self.plan(), {'5061-0239': [(12, 1, 'out'), (8, 2, 'out')],
                                       '5161-0251': [(3, 3, 'vietnam'), (2, 3, 'songdo'), (1, 3, 'songdo')]})
        sections = {section['key']: section['rows'] for section in spread_sections(DAY, _items())}
        self.assertEqual([(row['pallet'], row['part_no'], row['boxes']) for row in sections['out']],
                         [(1, '5061-0239', 12), (2, '5061-0239', 8)])
        # 같은 파렛트·같은 도착처로 두 번 넣은 것은 전개용 표에서 한 줄로 더한다
        self.assertEqual([(row['pallet'], row['boxes'], row['overseas']) for row in sections['songdo']],
                         [(3, 3, False), (3, 3, True)])
        self.save(('5061-0239', '20', '1', 'out'))                  # 한 줄로 다시 넣으면 나눴던 줄은 없어진다
        self.assertEqual(self.plan()['5061-0239'], (20, 1, 'out'))

    def test_a_bad_number_saves_nothing(self):
        response = self.save(('5061-0239', '20', '1', 'out'), ('CKC1C-00200', '4', '0', 'out'))
        self.assertContains(response, 'CKC1C-00200: 파렛트 번호은(는) 1~99')
        self.assertEqual(self.plan(), {})
        response = self.save(('NOBOX', '2', '1', 'out'))
        self.assertContains(response, '박스 포장수량이 없어')
        response = self.save(('CKC1C-00200', '', '2', 'out'))
        self.assertContains(response, '파렛트 번호만 있고 박스 수가 없습니다')
        self.assertEqual(self.plan(), {})

    def test_viewer_cannot_save_a_plan(self):
        viewer = User.objects.create(username='plan-viewer')
        viewer.profile.can_wms_customer_ship_view = True
        viewer.profile.save()
        self.client.force_login(viewer)
        self.save(('5061-0239', '20', '1', 'out'))
        self.assertEqual(self.plan(), {})

    def test_sections_follow_destination_and_pallet_order(self):
        self.save(('5061-0239', '20', '2', 'out'), ('CKC1C-00200', '40', '1', 'out'), ('5161-0251', '3', '', 'vietnam'))
        sections = {section['key']: section['rows'] for section in spread_sections(DAY, _items())}
        self.assertEqual([(row['pallet'], row['part_no'], row['boxes'], row['box_type'], row['box_qty'])
                          for row in sections['out']],
                         [(1, 'CKC1C-00200', 40, 'KCB-10호', 900), (2, '5061-0239', 20, 'KCB-13호', 8000)])
        self.assertEqual([(row['pallet'], row['part_no'], row['boxes'], row['overseas']) for row in sections['songdo']],
                         [(None, '5161-0251', 3, True)])

    def test_excel_download_follows_the_shared_sheet_form(self):
        self.save(('5061-0239', '20', '1', 'out'), ('5161-0251', '3', '3', 'vietnam'))
        excel = self.client.get(reverse('material:customer_shipping_excel'), {'tab': 'backlog', 'date': DAY.isoformat()})
        self.assertIn(quote('경신_출하리스트_전개용_20261204.xlsx'), excel['Content-Disposition'])
        sheet = openpyxl.load_workbook(BytesIO(excel.content)).active
        self.assertEqual(sheet.title, '출하리스트(전개용)')
        self.assertIn('B2:G2', map(str, sheet.merged_cells.ranges))
        self.assertTrue(str(sheet['B2'].value).startswith('경신 (커넥터) 출하 리스트'))
        self.assertEqual(sheet['B4'].value, '■ 사외창고')
        self.assertEqual([cell.value for cell in sheet[5]][1:7], ['파렛트', '포장사양', '품번', '품명', 'SNP', '출하 박스수량'])
        self.assertEqual([cell.value for cell in sheet[6]][1:7], [1, 'KCB-13호', '5061-0239', 'JOINT CAP', 8000, 20])
        self.assertEqual(sheet['B7'].value, '■ 송도공장')
        self.assertEqual([cell.value for cell in sheet[9]][1:8], [3, 'KCB-06호', '5161-0251', 'DOOR 22M TPA', 10000, 3, '베트남'])

    def test_plan_reduces_what_is_left_until_the_shipping_list_replaces_it(self):
        today = timezone.localdate()
        save_backlog([{'order_no': '4501', 'order_line': '00010', 'customer_part_no': '5061-0239', 'part_no': '5061-0239',
                       'part_name': '', 'order_qty': 800_000, 'open_qty': 800_000, 'due_date': date(2026, 12, 31),
                       'order_remark': ''}], 't.xlsx', self.editor)
        self.save(('5061-0239', '20', '1', 'out'), day=today)
        self.save(('5061-0239', '10', '1', 'out'), day=today + timedelta(days=1))
        self.save(('5061-0239', '5', '1', 'out'), day=today - timedelta(days=1))          # 올린 날보다 앞선 계획은 세지 않는다

        def line():
            return backlog_status(_items(), plan_date=today)['lines'][0]

        CustomerShipPlanRow.objects.create(ship_date=today, part_no='5061-0239', boxes=5, pallet_no=2)   # 둘째 파렛트
        self.assertEqual((line()['planned'], line()['left'], line()['left_boxes'], line()['plan_boxes']),
                         (280_000, 520_000, 65, 25))
        # 오늘 출하리스트를 짜면 오늘 몫은 계획 대신 출하리스트 수량으로 센다 (두 번 빠지지 않는다)
        CustomerShipListRow.objects.create(ship_date=today, part_no='5061-0239', lot_date=date(2026, 12, 1), quantity=152_000)
        self.assertEqual((line()['planned'], line()['left']), (232_000, 568_000))

    def test_backlog_lines_follow_the_master_order(self):
        rows = [{'order_no': '4501', 'order_line': f'{number:05d}', 'customer_part_no': part_no, 'part_no': part_no,
                 'part_name': '', 'order_qty': 9_000, 'open_qty': 9_000, 'due_date': due, 'order_remark': ''}
                for number, (part_no, due) in enumerate((('ZZ-NEW', date(2026, 12, 1)), ('5161-0251', date(2026, 12, 9)),
                                                         ('5061-0239', date(2026, 12, 31))))]
        save_backlog(rows, 't.xlsx', self.editor)
        self.assertEqual([line['part_no'] for line in backlog_status(_items())['lines']],
                         ['5061-0239', '5161-0251', 'ZZ-NEW'])          # 기준정보 순서, 기준정보에 없는 품번은 맨 아래

    def test_backlog_tab_shows_the_plan_inputs_and_keeps_planned_parts_visible(self):
        today = timezone.localdate()
        save_backlog([{'order_no': '4501', 'order_line': '00010', 'customer_part_no': 'CKC1C-00200', 'part_no': 'CKC1C-00200',
                       'part_name': '', 'order_qty': 9_000, 'open_qty': 9_000, 'due_date': date(2026, 12, 31),
                       'order_remark': ''}], 't.xlsx', self.editor)
        self.save(('CKC1C-00200', '10', '2', 'songdo'), day=today)                          # 남은 수량 0이 된다
        response = self.client.get(reverse('material:customer_shipping'), {'tab': 'backlog'})
        self.assertEqual([line['part_no'] for line in response.context['backlog']['lines']], ['CKC1C-00200'])
        self.assertContains(response, 'name="boxes" form="csPlanForm" value="10"')
        self.assertContains(response, 'name="pallet_no" form="csPlanForm" value="2"')
        self.assertEqual((response.context['backlog']['plan_boxes'], response.context['backlog']['plan_pallets']), (10, 1))
