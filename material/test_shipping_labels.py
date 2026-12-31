"""경신출하관리의 박스 라벨: 출하리스트의 줄을 박스마다 한 장씩, 엑셀 라벨 프로그램과 같은 바코드로 찍는다."""
from datetime import date, timedelta

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from .models import CustomerShipItem, CustomerShipListRow, CustomerShipRecord, CustomerShipUpload
from .shipping_labels import PATTERNS, code128_bars, code128_values, day_labels

DAY, LOT = date(2026, 12, 9), date(2026, 11, 24)


class Code128Tests(TestCase):
    def test_check_values_match_what_the_excel_label_program_printed(self):
        # 엑셀 「라벨출력」 시트에 남아 있던 세 장의 바코드 글자. 그 글꼴은 기호값 0~94를 글자 32~126에 둔다.
        for text, check_letter in (('PEKC28-K0141Q2000S20261124B0002', '='), ('PEKC28-K0141Q2000S20261124B0003', '\\'),
                                   ('PEKC28-K0141Q2000S20261124B0004', '{')):
            values = code128_values(text)
            self.assertEqual((values[0], values[-1]), (104, 106))                # B 세트 시작, 종료
            self.assertEqual(values[-2], ord(check_letter) - 32, text)
            self.assertEqual(values[1:-2], [ord(letter) - 32 for letter in text])
        self.assertEqual(code128_values('123456')[-2], 16)                       # 엑셀 자체 점검 매크로의 기준값

    def test_bar_table_is_well_formed(self):
        self.assertEqual(len(PATTERNS), 107)
        self.assertEqual(len(set(PATTERNS)), 107)
        for value, pattern in enumerate(PATTERNS[:106]):
            self.assertEqual((len(pattern), sum(map(int, pattern))), (6, 11), value)
            self.assertEqual(sum(map(int, pattern[0::2])) % 2, 0, value)         # 막대 칸 수의 합은 짝수
        self.assertEqual((PATTERNS[104], PATTERNS[106]), ('211214', '2331112'))
        drawn = code128_bars('AB')
        self.assertEqual(drawn['modules'], 11 * 4 + 13)                          # 시작 + 2글자 + 검사값, 종료 13칸
        self.assertEqual(drawn['bars'][:3], [(0, 2), (3, 1), (6, 1)])
        self.assertEqual(len(drawn['bars']), 3 * 4 + 4)

    def test_letters_a_barcode_cannot_hold_are_refused(self):
        for text in ('', 'P가나', 'A\tB'):
            with self.assertRaises(ValueError):
                code128_values(text)


class ShippingLabelTests(TestCase):
    def setUp(self):
        self.user = User.objects.create(username='label-test', is_superuser=True)
        self.client.force_login(self.user)
        self.items = [
            CustomerShipItem.objects.create(customer_part_no='EKC28-K0141', part_no='EKC28-K0141',
                                            part_name='LIF 61M MOVING PLATE', box_qty=2000, sort_order=10),
            CustomerShipItem.objects.create(customer_part_no='RKC02-11185', part_no='RKC02-11185',
                                            part_name='LIF 2F HOUSING', box_qty=2000, sort_order=20),
            CustomerShipItem.objects.create(customer_part_no='NOBOX-1', part_no='NOBOX-1', part_name='NO BOX',
                                            box_qty=0, sort_order=30),
        ]
        self.url = reverse('material:customer_shipping_labels')

    def add(self, part_no, quantity, position):
        return CustomerShipListRow.objects.create(ship_date=DAY, part_no=part_no, lot_date=LOT, quantity=quantity,
                                                  destination='out', position=position)

    def texts(self, labels):
        return [[label['text'] for label in sheet] for sheet in labels['sheets']]

    def test_one_label_per_box_with_the_serials_of_the_list(self):
        self.add('EKC28-K0141', 10000, 1)                                        # 5박스 → 1~5
        labels = day_labels(DAY, self.items)
        self.assertEqual(labels['label_count'], 5)
        self.assertEqual(self.texts(labels), [
            ['PEKC28-K0141Q2000S20261124B000%d' % serial for serial in (1, 2, 3, 4)],
            ['PEKC28-K0141Q2000S20261124B0005'],
        ])
        first = labels['sheets'][0][0]
        self.assertEqual((first['part_no'], first['part_name'], first['quantity'], first['lot_text'], first['serial']),
                         ('EKC28-K0141', 'LIF 61M MOVING PLATE', 2000, '20261124', '0001'))
        self.assertTrue(first['barcode']['bars'])

    def test_customer_part_no_is_printed_beside_ours_but_stays_out_of_the_barcode(self):
        self.items.append(CustomerShipItem.objects.create(customer_part_no='CKC14-30008', part_no='5061-0239',
                                                          part_name='30F JOINT CAP', box_qty=8000, sort_order=40))
        self.add('5061-0239', 8000, 1)
        self.add('EKC28-K0141', 2000, 2)                                         # 두 품번이 같으면 한 번만
        labels = day_labels(DAY, self.items)
        self.assertEqual(self.texts(labels), [['P5061-0239Q8000S20261124B0001'], ['PEKC28-K0141Q2000S20261124B0001']])
        page = self.client.get(self.url, {'date': DAY.isoformat()}).content.decode()
        self.assertIn('<div class="value">5061-0239 / CKC14-30008</div>', page)
        self.assertIn('<div class="value">EKC28-K0141</div>', page)

    def test_part_filled_box_prints_the_quantity_on_the_list_not_the_box_quantity(self):
        self.add('RKC02-11185', 900, 1)                                          # 샘플: 2,000개 박스에 900개만
        self.add('EKC28-K0141', 4500, 2)                                         # 2,000 + 2,000 + 500
        labels = day_labels(DAY, self.items)
        self.assertEqual(self.texts(labels), [
            ['PRKC02-11185Q900S20261124B0001'],
            ['PEKC28-K0141Q2000S20261124B0001', 'PEKC28-K0141Q2000S20261124B0002', 'PEKC28-K0141Q500S20261124B0003'],
        ])
        self.assertEqual(labels['part_filled_count'], 2)
        self.assertEqual(labels['sheets'][0][0]['quantity'], 900)

    def test_rows_start_a_new_sheet_unless_asked_to_pack(self):
        first = self.add('RKC02-11185', 900, 1)
        self.add('EKC28-K0141', 4000, 2)
        self.assertEqual([len(sheet) for sheet in day_labels(DAY, self.items)['sheets']], [1, 2])
        self.assertEqual([len(sheet) for sheet in day_labels(DAY, self.items, pack=True)['sheets']], [3])
        only = day_labels(DAY, self.items, row_ids={first.pk})                   # 고른 줄만
        self.assertEqual(self.texts(only), [['PRKC02-11185Q900S20261124B0001']])
        self.assertEqual([entry['chosen'] for entry in only['rows']], [True, False])

    def test_row_without_box_quantity_is_listed_but_makes_no_label(self):
        self.add('NOBOX-1', 500, 1)
        labels = day_labels(DAY, self.items)
        self.assertEqual((labels['label_count'], labels['sheets']), (0, []))
        self.assertIn('박스 포장수량', labels['rows'][0]['reason'])

    def test_print_page_and_the_button_on_the_list(self):
        self.add('RKC02-11185', 900, 1)
        page = self.client.get(self.url, {'date': DAY.isoformat()})
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'PRKC02-11185Q900S20261124B0001')
        # 화면에는 위치 맞추기용 견본 라벨 4장의 바코드도 같이 들어 있다
        sample = 4 * len(code128_bars('PTEST-LABELQ0S00000000B0000')['bars'])
        self.assertContains(page, '<rect', count=sample + len(code128_bars('PRKC02-11185Q900S20261124B0001')['bars']))
        self.assertContains(page, '테스트 페이지 인쇄')
        self.assertContains(page, 'MADE IN KOREA')
        self.assertContains(page, 'id="labelShiftX"')                            # 인쇄 위치 조정 칸
        self.assertNotContains(page, '{#')
        upload = CustomerShipUpload.objects.create(file_name='t.xlsx')           # 납품 내역이 있어야 리스트가 열린다
        CustomerShipRecord.objects.create(upload=upload, row_key='label-1', part_no='RKC02-11185', quantity=2000,
                                          lot_date=date(2026, 11, 1), invoice_no='A1', invoice_date=date(2026, 11, 2))
        listing = self.client.get(reverse('material:customer_shipping'), {'tab': 'list', 'date': DAY.isoformat()})
        self.assertContains(listing, self.url + '?date=' + DAY.isoformat())


class LabelHistoryTests(TestCase):
    """발행내역: 한 번 발행한 품번·LOT·시리얼은 새 라벨로 다시 나오지 않는다 (고객 요구사항). 재발행만 된다."""

    def setUp(self):
        self.user = User.objects.create(username='label-log-test', is_superuser=True)
        self.client.force_login(self.user)
        self.items = [CustomerShipItem.objects.create(customer_part_no='EKC28-K0141', part_no='EKC28-K0141',
                                                      part_name='LIF 61M MOVING PLATE', box_qty=2000, sort_order=10)]
        self.issue_url = reverse('material:customer_shipping_labels_issue')

    def add(self, quantity, day=DAY, lot=LOT, position=1):
        return CustomerShipListRow.objects.create(ship_date=day, part_no='EKC28-K0141', lot_date=lot, quantity=quantity,
                                                  destination='out', position=position)

    def excel(self, serials, day, lot=LOT):
        from .shipping_label_log import save_label_history
        return save_label_history([{'ship_date': day, 'part_no': 'EKC28-K0141', 'lot_date': lot, 'serial': serial,
                                    'quantity': 2000} for serial in serials], self.user)

    def numbers(self, day=DAY):
        from .customer_shipping import shipping_list
        return [(line['serial_start'], line['serial_end'], sorted(line['issued']))
                for line in shipping_list(day, self.items)['lines']]

    def stored(self):
        from .models import CustomerShipLabel
        return sorted(CustomerShipLabel.objects.values_list('serial', flat=True))

    def test_issuing_records_the_labels_and_a_second_issue_is_only_a_reissue(self):
        from .models import CustomerShipLabel
        from .shipping_labels import issue_labels
        row = self.add(6000)
        self.assertEqual(issue_labels(DAY, self.items, {row.pk}, self.user), (3, 0))
        self.assertEqual(self.stored(), [1, 2, 3])
        self.assertEqual(self.numbers(), [(1, 3, [1, 2, 3])])
        with self.assertRaises(ValueError):                                      # 그냥 다시 누르면 막는다
            issue_labels(DAY, self.items, {row.pk}, self.user)
        self.assertEqual(issue_labels(DAY, self.items, {row.pk}, self.user, reissue=True), (0, 3))
        self.assertEqual(self.stored(), [1, 2, 3])                               # 재발행은 새 번호를 만들지 않는다
        self.assertEqual(set(CustomerShipLabel.objects.values_list('reprint_count', 'source')), {(1, 'web')})

    def test_numbers_already_printed_on_an_earlier_day_are_never_given_again(self):
        # 납품 내역으로는 이 LOT이 나간 적이 없지만, 엑셀로 1~8번 라벨을 찍은 기록이 있다 (찍고 안 나갔거나 반 박스 라벨)
        self.excel(range(1, 9), date(2026, 12, 1))
        row = self.add(4000)
        self.assertEqual(self.numbers(), [(9, 10, [])])                          # 1번이 아니라 9번부터
        from .shipping_labels import issue_labels
        issue_labels(DAY, self.items, {row.pk}, self.user)
        self.assertEqual(self.stored(), list(range(1, 11)))
        page = self.client.get(reverse('material:customer_shipping_labels'), {'date': DAY.isoformat(), 'row': row.pk})
        self.assertContains(page, 'PEKC28-K0141Q2000S20261124B0009')
        self.assertNotContains(page, 'PEKC28-K0141Q2000S20261124B0001')

    def test_labels_printed_in_excel_on_the_same_day_belong_to_that_days_rows(self):
        self.excel([1, 2, 3], DAY)                                               # 오늘 엑셀로 이미 찍은 것
        self.add(6000)
        self.add(4000, position=2)
        self.assertEqual(self.numbers(), [(1, 3, [1, 2, 3]), (4, 5, [])])        # 첫 줄은 발행됨, 둘째 줄은 새 번호
        entries = day_labels(DAY, self.items)['rows']
        self.assertEqual([(entry['state'], entry['chosen']) for entry in entries], [('issued', False), ('none', True)])

    def test_numbers_issued_for_a_later_day_are_skipped(self):
        from .shipping_labels import issue_labels
        tomorrow = date(2026, 12, 10)
        later = self.add(4000, day=tomorrow)                                     # 내일 것을 먼저 발행: 1~2
        issue_labels(tomorrow, self.items, {later.pk}, self.user)
        self.add(6000)                                                           # 그 뒤에 오늘 줄을 넣으면 3~5
        self.assertEqual(self.numbers(), [(3, 5, [])])
        self.assertEqual(self.numbers(tomorrow), [(1, 2, [1, 2])])               # 발행한 줄은 찍힌 번호 그대로

    def test_issued_row_keeps_its_numbers_and_a_removed_rows_numbers_are_not_reused(self):
        from .shipping_labels import issue_labels
        first = self.add(6000)
        issue_labels(DAY, self.items, {first.pk}, self.user)                     # 1~3
        first.delete()                                                           # 줄을 빼도 발행내역은 남는다
        self.assertEqual(self.stored(), [1, 2, 3])
        again = self.add(10000)                                                  # 수량을 고쳐 다시 넣음: 5박스
        self.assertEqual(self.numbers(), [(1, 5, [1, 2, 3])])                    # 1~3은 이미 발행, 4~5만 새 번호
        with self.assertRaises(ValueError):
            issue_labels(DAY, self.items, {again.pk}, self.user)
        self.assertEqual(issue_labels(DAY, self.items, {again.pk}, self.user, reissue=True), (2, 3))
        self.assertEqual(self.stored(), [1, 2, 3, 4, 5])
        other = self.add(2000, day=date(2026, 12, 11))                           # 다른 날 같은 LOT은 6번부터
        self.assertEqual(self.numbers(date(2026, 12, 11)), [(6, 6, [])])
        self.assertTrue(other.pk)

    def test_excel_history_sheet_is_read_and_loading_twice_adds_nothing(self):
        import openpyxl
        from datetime import datetime
        from .shipping_label_log import read_label_history, save_label_history
        book = openpyxl.Workbook()
        sheet = book.active
        sheet.title = '발행내역'
        sheet.append(['발행일', '바코드', '품번', '품명', '수량', 'LOT NO', '시리얼번호', '중복위치'])
        sheet.append([datetime(2026, 12, 1), '*PEKC28-K0141Q2000S20261124B0001*', 'EKC28-K0141', 'N', 2000, 20261124, '0001', ''])
        sheet.append([datetime(2026, 12, 1), '*PEKC28-K0141Q2000S20261124B0002*', 'EKC28-K0141', 'N', '2,000', '20261124', '0002', ''])
        sheet.append([datetime(2026, 12, 1), 'x', 'EKC28-K0141', 'N', 2000, 'bad', '0003', ''])
        found, bad = read_label_history(book)
        self.assertEqual(([(label['serial'], label['quantity'], label['lot_date']) for label in found], bad),
                         ([(1, 2000, LOT), (2, 2000, LOT)], 1))
        self.assertEqual(save_label_history(found, self.user), (2, 0))
        self.assertEqual(save_label_history(found, self.user), (0, 2))
        sheet.title = '다른 시트'
        with self.assertRaises(ValueError):
            read_label_history(book)

    def test_issue_button_records_then_opens_the_print_page(self):
        row = self.add(4000)
        page = self.client.get(reverse('material:customer_shipping_labels'), {'date': DAY.isoformat()})
        self.assertContains(page, 'class="label slot-1 draft"')                  # 미발행 라벨은 인쇄되지 않는 표시
        self.assertFalse(page.context['print_now'])
        sent = self.client.post(self.issue_url, {'date': DAY.isoformat(), 'row': [row.pk]})
        self.assertIn('print=1', sent['Location'])
        self.assertEqual(self.stored(), [1, 2])
        page = self.client.get(sent['Location'])
        self.assertTrue(page.context['print_now'])
        self.assertNotContains(page, 'draft"')
        self.assertContains(page, '새로 발행 2장')
        self.client.post(self.issue_url, {'date': DAY.isoformat(), 'row': [row.pk]})          # 재발행 확인 없이 다시
        from .models import CustomerShipLabel
        self.assertEqual(set(CustomerShipLabel.objects.values_list('reprint_count', flat=True)), {0})
        self.client.post(self.issue_url, {'date': DAY.isoformat(), 'row': [row.pk], 'reissue': '1'})
        self.assertEqual(set(CustomerShipLabel.objects.values_list('reprint_count', flat=True)), {1})

    def test_voiding_frees_the_numbers_and_keeps_the_record(self):
        from .models import CustomerShipLabel, CustomerShipListEvent
        void_url = reverse('material:customer_shipping_labels_void')
        row = self.add(6000)                                                     # 3박스 → 1~3
        self.client.post(self.issue_url, {'date': DAY.isoformat(), 'row': [row.pk]})
        self.assertEqual(self.numbers(), [(1, 3, [1, 2, 3])])
        self.client.post(void_url, {'date': DAY.isoformat(), 'row': [row.pk]})
        self.assertEqual(self.numbers(), [(1, 3, [])])                           # 다시 미발행, 번호는 그대로 1~3
        self.assertEqual(CustomerShipLabel.objects.filter(voided_at__isnull=False).count(), 3)
        self.assertTrue(CustomerShipListEvent.objects.filter(action='label_void').exists())
        self.client.post(self.issue_url, {'date': DAY.isoformat(), 'row': [row.pk]})          # 같은 번호로 다시 발행
        self.assertEqual(self.numbers(), [(1, 3, [1, 2, 3])])
        self.assertEqual(CustomerShipLabel.objects.filter(voided_at__isnull=True).count(), 3)
        self.assertEqual(CustomerShipLabel.objects.count(), 6)                    # 취소한 기록 3장은 남는다
        self.assertEqual(self.excel([1, 2, 3, 4], DAY), (1, 3))                   # 엑셀 파일을 다시 올려도 되살아나지 않는다

    def test_a_voided_lot_starts_from_one_again_on_a_later_day(self):
        row = self.add(4000)
        self.client.post(self.issue_url, {'date': DAY.isoformat(), 'row': [row.pk]})
        self.client.post(reverse('material:customer_shipping_labels_void'), {'date': DAY.isoformat(), 'row': [row.pk]})
        row.delete()
        self.add(4000, day=DAY + timedelta(days=1))
        self.assertEqual(self.numbers(DAY + timedelta(days=1)), [(1, 2, [])])                       # 취소하지 않았다면 3~4가 됐을 것이다

    def test_a_row_with_issued_labels_cannot_be_removed_until_they_are_voided(self):
        row = self.add(4000)
        remove = reverse('material:customer_shipping_list_delete', args=[row.pk])
        self.client.post(self.issue_url, {'date': DAY.isoformat(), 'row': [row.pk]})
        self.client.post(remove)
        self.assertTrue(CustomerShipListRow.objects.filter(pk=row.pk).exists())  # 발행된 줄은 빠지지 않는다
        self.client.post(reverse('material:customer_shipping_labels_void'), {'date': DAY.isoformat(), 'row': [row.pk]})
        self.client.post(remove)
        self.assertFalse(CustomerShipListRow.objects.filter(pk=row.pk).exists())

    def test_voiding_is_refused_on_a_closed_day(self):
        from .models import CustomerShipLabel, CustomerShipListClose
        row = self.add(4000)
        self.client.post(self.issue_url, {'date': DAY.isoformat(), 'row': [row.pk]})
        CustomerShipListClose.objects.create(ship_date=DAY, closed_by=self.user)
        self.client.post(reverse('material:customer_shipping_labels_void'), {'date': DAY.isoformat(), 'row': [row.pk]})
        self.assertEqual(CustomerShipLabel.objects.filter(voided_at__isnull=False).count(), 0)

    def test_a_label_can_be_reissued_again_and_again_and_the_print_window_has_its_own_button(self):
        # 재발행 화면에서 인쇄 창이 자동으로 안 열린 적이 있다: 직접 여는 단추를 항상 같이 둔다
        from .models import CustomerShipLabel
        row = self.add(4000)
        self.client.post(self.issue_url, {'date': DAY.isoformat(), 'row': [row.pk]})
        for count in (1, 2, 3):
            sent = self.client.post(self.issue_url, {'date': DAY.isoformat(), 'row': [row.pk], 'reissue': '1'})
            self.assertIn('print=1', sent['Location'])
            self.assertEqual(set(CustomerShipLabel.objects.values_list('reprint_count', flat=True)), {count})
            page = self.client.get(sent['Location'])
            self.assertTrue(page.context['print_now'])
            self.assertContains(page, 'id="labelPrintNow"')
            self.assertNotContains(page, 'draft"')
        self.assertEqual(self.stored(), [1, 2])                                  # 번호는 그대로, 새로 생기지 않는다
        plain = self.client.get(reverse('material:customer_shipping_labels'), {'date': DAY.isoformat()})
        self.assertNotContains(plain, 'id="labelPrintNow"')
        # 전부 발행된 날은 미리 고른 줄이 없어 찍을 장이 0이지만, 줄을 골라 재발행할 수 있게 단추는 잠그지 않는다
        self.assertEqual(plain.context['labels']['sheets'], [])
        self.assertContains(plain, 'id="labelIssue">')
        self.assertContains(plain, 'id="labelPickAll"')


class LabelTestPageTests(TestCase):
    def test_test_page_uses_sample_values_and_records_nothing(self):
        from material.models import CustomerShipLabel
        from material.shipping_labels import test_labels

        labels = test_labels()
        self.assertEqual(len(labels), 4)
        self.assertEqual(labels[0]['text'], 'PTEST-LABELQ0S00000000B0000')
        self.assertTrue(labels[0]['barcode']['bars'])
        self.assertEqual(CustomerShipLabel.objects.count(), 0)

    def test_printer_setup_file_downloads_as_a_windows_batch_file(self):
        self.client.force_login(User.objects.create_superuser('labelsetup', password='x'))
        response = self.client.get(reverse('material:customer_shipping_labels_printer_setup'))
        self.assertEqual(response.status_code, 200)
        self.assertIn('label_printer_setup.bat', response['Content-Disposition'])
        body = response.content.decode('utf-8')
        self.assertTrue(body.startswith('@echo off\r\n'))
        self.assertNotIn('\n', body.replace('\r\n', ''))        # 줄 끝은 모두 CRLF
        self.assertIn('JobInputBin', body)         # 급지함(트레이 3)과
        self.assertIn('PageMediaType', body)       # 용지 종류(라벨용지)를 맞춘다
        self.assertIn('Read-Host', body)           # 어느 프린터로 할지는 실행한 사람이 고른다

    def test_label_page_stays_in_the_production_menu(self):
        self.client.force_login(User.objects.create_superuser('labelmenu', password='x'))
        page = self.client.get(reverse('material:customer_shipping_labels')).content.decode()
        list_page = self.client.get(reverse('material:customer_shipping')).content.decode()
        marker = 'id="collapseProdPlanning"' if 'id="collapseProdPlanning"' in list_page else '생산기획팀'
        self.assertIn(marker, list_page)
        self.assertIn(marker, page)        # 라벨 화면도 출하 화면과 같은 왼쪽 메뉴(생산현장)를 쓴다
