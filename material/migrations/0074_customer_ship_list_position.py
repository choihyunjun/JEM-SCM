from django.db import migrations, models


def place_rows(apps, schema_editor):
    """이미 있는 줄에 자리를 매긴다: 넣은 순서대로 놓되, 같은 품번은 붙이고 그 안에서는 LOT 순으로."""
    Row = apps.get_model('material', 'CustomerShipListRow')
    days = {}
    for row in Row.objects.order_by('customer', 'ship_date', 'id'):
        days.setdefault((row.customer, row.ship_date), []).append(row)
    for rows in days.values():
        placed = []
        for row in rows:
            same = [index for index, other in enumerate(placed) if other.part_no == row.part_no]
            at = len(placed)
            if same:
                at = same[0]
                for index in same:
                    if placed[index].lot_date <= row.lot_date:
                        at = index + 1
            placed.insert(at, row)
        for position, row in enumerate(placed, start=1):
            row.position = position
            row.save(update_fields=['position'])


class Migration(migrations.Migration):

    dependencies = [
        ('material', '0073_customer_ship_pending_upload'),
    ]

    operations = [
        migrations.AddField(
            model_name='customershiplistrow',
            name='position',
            field=models.PositiveIntegerField(default=0, verbose_name='표시 순서'),
        ),
        migrations.AlterModelOptions(
            name='customershiplistrow',
            options={'ordering': ['ship_date', 'position', 'id'], 'verbose_name': '고객 출하리스트 줄',
                     'verbose_name_plural': '고객 출하리스트 줄'},
        ),
        migrations.RunPython(place_rows, migrations.RunPython.noop),
    ]
