from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ('material', '0074_customer_ship_list_position'),
    ]

    operations = [
        migrations.CreateModel(
            name='CustomerOverseasOrder',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('customer', models.CharField(default='경신', max_length=30, verbose_name='고객사')),
                ('order_no', models.CharField(max_length=30, verbose_name='수주번호')),
                ('order_line', models.CharField(max_length=10, verbose_name='수주항번')),
                ('customer_part_no', models.CharField(max_length=50, verbose_name='고객 품번')),
                ('part_no', models.CharField(blank=True, max_length=50, verbose_name='진영 품번')),
                ('part_name', models.CharField(blank=True, max_length=200, verbose_name='품명')),
                ('order_qty', models.BigIntegerField(verbose_name='수주량')),
                ('due_date', models.DateField(verbose_name='입고요청일')),
                ('order_remark', models.CharField(blank=True, max_length=200, verbose_name='전체비고')),
                ('item_remark', models.CharField(blank=True, max_length=200, verbose_name='품목비고')),
                ('box_qty', models.IntegerField(blank=True, null=True, verbose_name='BOX 수량')),
                ('pack_qty', models.IntegerField(blank=True, null=True, verbose_name='봉지수량')),
                ('supplier', models.CharField(blank=True, max_length=100, verbose_name='공급업체')),
                ('updated_at', models.DateTimeField(auto_now=True, verbose_name='등록·수정 일시')),
                ('updated_by', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, to=settings.AUTH_USER_MODEL, verbose_name='등록한 사람')),
            ],
            options={
                'verbose_name': '고객 해외 수주',
                'verbose_name_plural': '고객 해외 수주',
                'ordering': ['due_date', 'order_no', 'order_line', 'id'],
                'constraints': [models.UniqueConstraint(fields=('customer', 'order_no', 'order_line', 'customer_part_no'), name='uniq_customer_overseas_order')],
            },
        ),
    ]
