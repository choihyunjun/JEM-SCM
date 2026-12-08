"""출하리스트에 새 품번을 넣으면 같은 도착처 줄들의 맨 아래에 놓인다 (베트남을 다 넣은 뒤 송도공장을 추가해도 송도 묶음에 붙는다)."""
from datetime import date

from django.test import TestCase

from .customer_shipping import place_list_row
from .models import CustomerShipListRow

DAY, LOT = date(2026, 12, 8), date(2026, 12, 1)


class ShippingListOrderTests(TestCase):
    def add(self, part_no, destination, lot_date=LOT, after_id=None):
        row = CustomerShipListRow.objects.create(ship_date=DAY, part_no=part_no, lot_date=lot_date, quantity=1000,
                                                 destination=destination)
        place_list_row(row, after_id)
        return row

    def order(self):
        return [(row.part_no, row.destination)
                for row in CustomerShipListRow.objects.filter(ship_date=DAY).order_by('position', 'id')]

    def test_new_part_goes_under_the_rows_of_its_destination(self):
        self.add('OUT-1', 'out')
        self.add('SONG-1', 'songdo')
        self.add('VIET-1', 'vietnam')
        self.add('VIET-2', 'vietnam')
        self.add('SONG-2', 'songdo')                         # 베트남을 다 넣은 뒤에 넣어도 송도 묶음의 맨 아래
        self.add('OUT-2', 'out')
        self.assertEqual(self.order(), [('OUT-1', 'out'), ('OUT-2', 'out'), ('SONG-1', 'songdo'), ('SONG-2', 'songdo'),
                                        ('VIET-1', 'vietnam'), ('VIET-2', 'vietnam')])

    def test_first_row_of_a_destination_takes_its_place_in_the_usual_order(self):
        self.add('VIET-1', 'vietnam')
        self.add('SONG-1', 'songdo')                         # 송도 줄이 아직 없으면 베트남 위
        self.add('OUT-1', 'out')                             # 사외창고는 맨 위
        self.assertEqual([part for part, _place in self.order()], ['OUT-1', 'SONG-1', 'VIET-1'])

    def test_same_part_stays_next_to_its_rows_whatever_the_destination(self):
        self.add('OUT-1', 'out')
        self.add('SONG-1', 'songdo')
        self.add('OUT-1', 'songdo', lot_date=date(2026, 12, 2))      # 같은 품번은 붙여 둔다: 시리얼이 이어져야 한다
        self.assertEqual(self.order(), [('OUT-1', 'out'), ('OUT-1', 'songdo'), ('SONG-1', 'songdo')])

    def test_a_row_put_back_returns_to_where_it_was_taken_from(self):
        first = self.add('OUT-1', 'out')
        self.add('VIET-1', 'vietnam')
        self.add('SONG-9', 'songdo', after_id=first.pk)       # 방금 뺀 자리로 되돌아간다
        self.add('SONG-8', 'vietnam', after_id=0)
        self.assertEqual([part for part, _place in self.order()], ['SONG-8', 'OUT-1', 'SONG-9', 'VIET-1'])
