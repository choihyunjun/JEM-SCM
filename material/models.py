from django.db import models
from django.contrib.auth.models import User
from django.utils import timezone
import uuid

from .private_storage import PrivateStorage


class StockSyncRun(models.Model):
    started_at = models.DateTimeField(default=timezone.now)
    finished_at = models.DateTimeField(null=True, blank=True)
    status = models.CharField(max_length=12, default='running')
    summary = models.JSONField(default=dict)
    error = models.TextField(blank=True)

    class Meta:
        ordering = ['-id']


class MasterSyncRun(models.Model):
    """ERP 마스터 동기화(거래처·품목·업체 연결·BOM) 실행 기록. 화면의 '최근 동기화' 표시에 쓴다."""
    RUNNING, DONE, FAILED = 'running', 'done', 'failed'
    KIND_CHOICES = [('vendors', '거래처 동기화'), ('items', '품목 동기화'),
                    ('link_vendors', '입고이력 기반 업체 연결'), ('bom', 'BOM 동기화')]
    kind = models.CharField("종류", max_length=20, choices=KIND_CHOICES, db_index=True)
    trigger = models.CharField("실행 방식", max_length=10, default='manual',
                               choices=[('manual', '사람이 실행'), ('auto', '자동 실행')])
    user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, verbose_name="실행자")
    started_at = models.DateTimeField("시작", default=timezone.now)
    finished_at = models.DateTimeField("끝", null=True, blank=True)
    status = models.CharField("상태", max_length=10, default='running')
    summary = models.JSONField("결과 건수", default=dict)
    error = models.CharField("오류", max_length=300, blank=True)

    class Meta:
        ordering = ['-id']
        verbose_name = "ERP 마스터 동기화 기록"
        verbose_name_plural = "ERP 마스터 동기화 기록"


class LotConsumption(models.Model):
    """ERP 현재고 반영 때 선입선출로 소진 처리한 LOT 기록.

    수불 대장(MaterialTransaction)과 별개다: ERP 출고 이력이 이미 수불에 있으므로 여기 기록은
    재고 합계 계산에 쓰지 않고, '어느 LOT가 언제 얼마나 소진됐는가'를 추적하는 데만 쓴다.
    한 번의 재고 맞추기에서 창고·품목·LOT당 1행.
    """
    sync_run = models.ForeignKey(StockSyncRun, on_delete=models.SET_NULL, null=True, blank=True,
                                 related_name='lot_consumptions', verbose_name="재고 맞추기 회차")
    warehouse = models.ForeignKey('Warehouse', on_delete=models.CASCADE, verbose_name="창고")
    part = models.ForeignKey('orders.Part', on_delete=models.CASCADE, verbose_name="품목")
    lot_no = models.DateField("LOT 번호(생산일)", null=True, blank=True)
    production_lot = models.CharField("생산 LOT(배치)", max_length=20, null=True, blank=True)
    quantity = models.DecimalField("소진 수량", max_digits=20, decimal_places=4)
    remaining = models.DecimalField("소진 후 LOT 잔량", max_digits=20, decimal_places=4, default=0)
    consumed_at = models.DateTimeField("소진 처리 시각", default=timezone.now, db_index=True)

    class Meta:
        verbose_name = "LOT 소진 기록"
        verbose_name_plural = "LOT 소진 기록"
        ordering = ['-consumed_at', '-id']
        indexes = [models.Index(fields=['part', 'lot_no'], name='lotconsume_part_lot')]

    def __str__(self):
        return f"{self.part_id} {self.lot_no or self.production_lot or 'LOT 미확인'} -{self.quantity}"


class BOMCalculationJob(models.Model):
    """Temporary, user-owned calculation snapshot; never changes actual stock."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    owner = models.ForeignKey(User, on_delete=models.CASCADE)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)
    status = models.CharField(max_length=12, default='pending')
    revision = models.PositiveIntegerField(default=0)
    total = models.PositiveIntegerField(default=0)
    completed = models.PositiveIntegerField(default=0)
    snapshot = models.JSONField(default=dict)
    remaining = models.JSONField(default=dict)
    summary = models.JSONField(default=dict)
    error = models.CharField(max_length=300, blank=True)


class BOMCalculationRow(models.Model):
    job = models.ForeignKey(BOMCalculationJob, on_delete=models.CASCADE, related_name='rows')
    sequence = models.PositiveIntegerField()
    payload = models.JSONField(default=dict)
    has_bom = models.BooleanField(default=False)
    ready = models.BooleanField(default=False)

    class Meta:
        ordering = ['sequence']
        constraints = [models.UniqueConstraint(fields=['job', 'sequence'], name='bom_job_row_sequence')]

# SCM(Orders) 앱의 마스터 데이터 참조
from orders.models import Part, Vendor


# -----------------------------------------------------------------------------
# 1. 창고 기준정보 (Warehouse Master)
# -----------------------------------------------------------------------------
class Warehouse(models.Model):
    """
    창고/장소 기준정보
    예: 자재창고, 생산라인, 불량격리장, 예비창고 등
    """
    name = models.CharField("창고명", max_length=50) 
    code = models.CharField("창고코드", max_length=20, unique=True) # 예: WH_MAT, WH_LINE
    description = models.CharField("설명", max_length=200, blank=True, null=True)
    is_active = models.BooleanField("사용여부", default=True)
    is_production = models.BooleanField("제조현장 여부", default=False,
                                         help_text="체크하면 재고이동 시 라벨 선택 모달이 표시됩니다.")
    is_hidden_stock = models.BooleanField("재고 미표시", default=False,
                                           help_text="체크하면 대시보드/재고조회/ERP 비교 등 재고 표시 화면에서 이 창고의 재고가 제외됩니다. (예: 연말 결산용 격리 창고)")

    def __str__(self):
        return f"[{self.code}] {self.name}"

    class Meta:
        verbose_name = "창고(장소) 관리"
        verbose_name_plural = "1. 창고(장소) 관리"


# -----------------------------------------------------------------------------
# 2. 창고별 재고 현황 (Current Stock)
# -----------------------------------------------------------------------------
class MaterialStock(models.Model):
    """
    [WMS 핵심] 특정 창고에 특정 품목이 몇 개 있는지 저장 (Snapshot)
    - 기존 orders.Inventory는 '전체 총량' 개념이라면, 이것은 '위치별 수량'입니다.
    - LOT별 재고 관리 지원
    """
    warehouse = models.ForeignKey(Warehouse, on_delete=models.CASCADE, verbose_name="창고")
    part = models.ForeignKey(Part, on_delete=models.CASCADE, verbose_name="품목")
    lot_no = models.DateField("LOT 번호(생산일)", null=True, blank=True)
    # [LOT 관리품목 전용] ERP 생산입고 LOT번호(lotNb) 원문. lot_no(날짜)와 별개로,
    # ProductionLotItem에 등록된 품목만 채워짐 - 같은 날짜 안에서도 실제 생산 배치 단위로
    # 재고를 분리 추적하기 위함. 미등록 품목은 항상 NULL (기존 동작 그대로).
    production_lot = models.CharField("생산 LOT(배치)", max_length=20, null=True, blank=True)
    quantity = models.DecimalField("현재고", max_digits=20, decimal_places=4, default=0)

    # 로케이션(Rack/Bin) 관리까지 필요하다면 추후 여기에 location 필드 추가

    class Meta:
        verbose_name = "창고별 재고 현황"
        verbose_name_plural = "2. 창고별 재고 현황"
        unique_together = ('warehouse', 'part', 'lot_no', 'production_lot') # 한 창고에 같은 품목/LOT/배치가 중복되지 않도록
        constraints = [
            models.UniqueConstraint(fields=['warehouse', 'part', 'lot_no'],
                                    condition=models.Q(production_lot__isnull=True, lot_no__isnull=False),
                                    name='stock_unique_without_batch'),
            models.UniqueConstraint(fields=['warehouse', 'part', 'production_lot'],
                                    condition=models.Q(lot_no__isnull=True, production_lot__isnull=False),
                                    name='stock_unique_without_date'),
            models.UniqueConstraint(fields=['warehouse', 'part'],
                                    condition=models.Q(lot_no__isnull=True, production_lot__isnull=True),
                                    name='stock_unique_without_lot'),
        ]

    def __str__(self):
        # Part 모델의 part_no 필드 사용 (orders.models.Part)
        return f"{self.warehouse.name} | {self.part.part_no} : {self.quantity}개"


# -----------------------------------------------------------------------------
# 3. 수불 대장 (Transaction History)
# -----------------------------------------------------------------------------
class MaterialTransaction(models.Model):
    """
    [WMS 핵심] 모든 입고, 출고, 이동, 조정의 역사를 기록 (History)
    - 누가, 언제, 무엇을, 어디서, 어디로, 얼마나, 왜 움직였는가?
    """
    # 수불 유형 정의
    TYPE_CHOICES = [
        ('IN_SCM', 'SCM 납품입고'),     # 납품서 QR 스캔 입고
        ('IN_MANUAL', '수기 입고'),     # 담당자 수동 입력
        ('IN_ERP', 'ERP 입고'),        # ERP에서 동기화된 입고
        ('OUT_PROD', '생산 불출'),      # 생산 불출 (재고 감소)
        ('TRANSFER', '창고 이동'),      # A창고 -> B창고
        ('ADJUST', '재고 조정'),        # 실사 후 수량 강제 조정
        ('ADJ_ERP_IN', 'ERP 조정입고'),   # ERP 재고조정 입고
        ('ADJ_ERP_OUT', 'ERP 조정출고'),  # ERP 재고조정 출고
        ('ISU_ERP', 'ERP 생산출고'),    # ERP 생산출고 (원자재 투입)
        ('RCV_ERP', 'ERP 생산입고'),    # ERP 생산입고 (완제품 입고)
        ('TRF_ERP', 'ERP 재고이동'),    # ERP 재고이동 (창고간 이동)
        ('OUT_ERP', 'ERP 출고'),       # ERP 고객출고 (물류 출고)
        ('OUT_MANUAL', 'SCM 수기출고'), # SCM 수기 출고 처리
        ('OUT_RETURN', '반품 출고'),    # [신규 추가] 불량 반품 등
        ('LOT_ASSIGN', 'LOT 배분'),    # NULL 재고 → LOT 배분 (재고조사)
        ('LOT_CORRECT', 'LOT 수정'),   # 기존 LOT 수량 수정 (재고조사)
    ]

    transaction_no = models.CharField("수불번호", max_length=30, unique=True) # 예: TRX-20250112-0001
    
    # [수정] 내역 조회 시 필터링 속도를 위해 db_index=True 추가
    transaction_type = models.CharField("구분", max_length=20, choices=TYPE_CHOICES, db_index=True)
    
    # [수정] 날짜별 조회 속도를 위해 db_index=True 추가
    date = models.DateTimeField("처리일시", default=timezone.now, db_index=True)
    
    # 품목 및 수량
    part = models.ForeignKey(Part, on_delete=models.CASCADE, verbose_name="품목")
    lot_no = models.DateField("LOT 번호(생산일)", null=True, blank=True)
    production_lot = models.CharField("생산 LOT(배치)", max_length=20, null=True, blank=True)
    quantity = models.DecimalField("변동수량", max_digits=20, decimal_places=4) # 입고(+), 출고(-)

    # 위치 정보 (From -> To)
    # 입고 시: To만 있음 / 출고 시: From만 있음 / 이동 시: 둘 다 있음
    warehouse_from = models.ForeignKey(Warehouse, on_delete=models.SET_NULL, null=True, blank=True, related_name='tx_from', verbose_name="보낸 창고")
    warehouse_to = models.ForeignKey(Warehouse, on_delete=models.SET_NULL, null=True, blank=True, related_name='tx_to', verbose_name="받은 창고")
    
    # 변동 후 해당 창고의 재고량 (이력 추적용)
    result_stock = models.DecimalField("변동후 잔량", max_digits=20, decimal_places=4, default=0)

    # 관련 정보
    vendor = models.ForeignKey(Vendor, on_delete=models.SET_NULL, null=True, blank=True, verbose_name="관련 거래처")
    actor = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, verbose_name="처리자")
    remark = models.CharField("비고", max_length=200, blank=True, null=True)
    
    # 검사 이동이 어느 입고에서 발생했는지 직접 연결한다.
    source_incoming = models.ForeignKey(
        'self', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='inspection_transfers', verbose_name="원본 입고이력",
    )

    # SCM 연동용 (어떤 납품서로 들어왔는지)
    delivery_item = models.ForeignKey(
        'orders.DeliveryOrderItem', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='material_transactions', verbose_name='원본 납품서 품목',
    )
    ref_delivery_order = models.CharField("참조 납품서번호", max_length=50, blank=True, null=True)

    # ERP 연동
    erp_incoming_no = models.CharField("ERP입고번호", max_length=30, blank=True, null=True)
    ERP_SYNC_CHOICES = [
        ('NONE', '미대상'),
        ('PENDING', '대기'),
        ('SUCCESS', '성공'),
        ('FAILED', '실패'),
    ]
    erp_sync_status = models.CharField("ERP연동상태", max_length=10, choices=ERP_SYNC_CHOICES, default='NONE')
    erp_sync_message = models.CharField("ERP연동메시지", max_length=200, blank=True, null=True)

    class Meta:
        verbose_name = "수불(입출고) 이력"
        verbose_name_plural = "3. 수불(입출고) 이력"
        ordering = ['-date', '-id'] # 최신순 정렬

    def __str__(self):
        return f"[{self.get_transaction_type_display()}] {self.part.part_no} ({self.quantity})"


# -----------------------------------------------------------------------------
# 4. BOM 관리 (Bill of Materials)
# -----------------------------------------------------------------------------
class MovementExpiryEvent(models.Model):
    """수불/재고를 변경하지 않는 유효기간 계산용 제조일 지정 및 해제 이력."""
    movement = models.ForeignKey(MaterialTransaction, on_delete=models.SET_NULL,
                                 null=True, related_name='expiry_events')
    transaction_no = models.CharField('수불번호', max_length=30)
    previous_manufacturing_date = models.DateField('이전 제조일', null=True, blank=True)
    manufacturing_date = models.DateField('지정 제조일', null=True, blank=True)
    note = models.CharField('변경 사유', max_length=200, blank=True)
    actor = models.ForeignKey(User, on_delete=models.SET_NULL, null=True)
    created_at = models.DateTimeField('변경일시', auto_now_add=True)

    class Meta:
        ordering = ['-pk']
        verbose_name = '이동 유효기간 변경 이력'
        verbose_name_plural = '이동 유효기간 변경 이력'


class MovementVisibilityEvent(models.Model):
    """유효기간 이력 화면의 숨김/복원 기록. 원본 이동은 보존한다."""
    movement = models.ForeignKey(MaterialTransaction, on_delete=models.SET_NULL,
                                 null=True, related_name='visibility_events')
    transaction_no = models.CharField('수불번호', max_length=30)
    previous_hidden = models.BooleanField('이전 숨김 상태', default=False)
    hidden = models.BooleanField('숨김', default=False)
    actor = models.ForeignKey(User, on_delete=models.SET_NULL, null=True)
    created_at = models.DateTimeField('변경일시', auto_now_add=True)

    class Meta:
        ordering = ['-pk']
        verbose_name = '유효기간 이력 숨김 변경 기록'
        verbose_name_plural = '유효기간 이력 숨김 변경 기록'


class ERPIncomingOperation(models.Model):
    """Durable outgoing requests, committed together with the local stock change."""
    import uuid as _uuid

    id = models.UUIDField(primary_key=True, default=_uuid.uuid4, editable=False)
    kind = models.CharField(max_length=10, choices=[('REGISTER', '입고 등록'), ('DELETE', '입고 삭제'), ('MOVE', '재고이동 등록'),
                                                    ('MOVE_DEL', '재고이동 삭제')])
    transaction = models.ForeignKey(MaterialTransaction, on_delete=models.SET_NULL, null=True, blank=True,
                                    related_name='erp_operations')
    transaction_no = models.CharField(max_length=30, blank=True)
    payload = models.JSONField(default=dict)
    status = models.CharField(max_length=12, default='PENDING', choices=[
        ('PENDING', '전송 대기'), ('RUNNING', '전송 중'), ('SUCCESS', '완료'),
        ('FAILED', '실패'), ('REVIEW', 'ERP 확인 필요'), ('CANCELLED', '전송 취소'),
    ], db_index=True)
    erp_no = models.CharField(max_length=30, blank=True)
    message = models.TextField(blank=True)
    attempts = models.PositiveIntegerField(default=0)
    depends_on = models.ForeignKey('self', on_delete=models.PROTECT, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'ERP 입고 연동 요청'
        verbose_name_plural = 'ERP 입고 연동 요청'
        ordering = ['created_at']
        constraints = [
            models.UniqueConstraint(fields=['transaction'],
                condition=models.Q(kind='REGISTER', status__in=['PENDING', 'RUNNING', 'FAILED', 'REVIEW']),
                name='one_active_erp_receipt_request'),
            models.UniqueConstraint(fields=['erp_no'], condition=models.Q(kind='DELETE'),
                name='one_erp_receipt_delete_request'),
            models.UniqueConstraint(fields=['erp_no'], condition=models.Q(kind='MOVE_DEL'),
                name='one_erp_move_delete_request'),
        ]


class ERPIncomingEvent(models.Model):
    operation = models.ForeignKey(ERPIncomingOperation, on_delete=models.PROTECT, related_name='events')
    action = models.CharField(max_length=30)
    message = models.TextField(blank=True)
    actor = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)


class Product(models.Model):
    """
    [BOM] 모품 (완제품/반제품) 마스터
    - 제품 또는 반제품(사출품 등)의 정보를 저장
    """
    ACCOUNT_TYPE_CHOICES = [
        ('제품', '제품'),
        ('반제품', '반제품'),
    ]

    part_no = models.CharField("모품번", max_length=50, unique=True, db_index=True)
    part_name = models.CharField("모품명", max_length=200)
    spec = models.CharField("규격", max_length=100, blank=True, null=True)
    unit = models.CharField("재고단위", max_length=20, default='EA')
    account_type = models.CharField("계정구분", max_length=20, choices=ACCOUNT_TYPE_CHOICES, default='제품')
    procurement_type = models.CharField("조달구분", max_length=20, default='생산')
    is_bom_registered = models.BooleanField("BOM등록여부", default=True)
    is_active = models.BooleanField("사용여부", default=True)

    created_at = models.DateTimeField("등록일시", auto_now_add=True)
    updated_at = models.DateTimeField("수정일시", auto_now=True)

    class Meta:
        verbose_name = "모품(제품) 마스터"
        verbose_name_plural = "4. 모품(제품) 마스터"
        ordering = ['part_no']

    def __str__(self):
        return f"[{self.account_type}] {self.part_no} - {self.part_name}"

    def get_bom_items(self):
        """해당 제품의 BOM 구성품목 조회"""
        return self.bom_items.filter(is_active=True).order_by('seq')

    def calculate_requirement(self, qty):
        """생산수량에 따른 자재 소요량 계산"""
        result = []
        for item in self.get_bom_items():
            required_qty = item.required_qty * qty
            result.append({
                'child_part_no': item.child_part_no,
                'child_part_name': item.child_part_name,
                'child_spec': item.child_spec,
                'child_unit': item.child_unit,
                'unit_qty': item.required_qty,
                'required_qty': required_qty,
                'vendor_name': item.vendor_name,
            })
        return result


class BOMItem(models.Model):
    """
    [BOM] 자품 (자재/부품) - BOM 구성품목
    - 특정 모품(Product)을 만들기 위해 필요한 자재 정보
    """
    SUPPLY_TYPE_CHOICES = [
        ('자재', '자재'),
        ('사급', '사급'),
    ]

    product = models.ForeignKey(Product, on_delete=models.CASCADE, related_name='bom_items', verbose_name="모품")
    seq = models.IntegerField("순번", default=1)

    # 자품 정보
    child_part_no = models.CharField("자품번", max_length=50, db_index=True)
    child_part_name = models.CharField("자품명", max_length=200)
    child_spec = models.CharField("규격", max_length=100, blank=True, null=True)
    child_unit = models.CharField("재고단위", max_length=20, default='EA')

    # 소요량 정보
    net_qty = models.DecimalField("정미수량", max_digits=15, decimal_places=6, default=0)
    loss_rate = models.DecimalField("LOSS(%)", max_digits=5, decimal_places=2, null=True, blank=True)
    required_qty = models.DecimalField("필요수량", max_digits=15, decimal_places=6, default=0)

    # 조달 정보
    supply_type = models.CharField("사급구분", max_length=20, choices=SUPPLY_TYPE_CHOICES, default='자재')
    outsource_type = models.CharField("외주구분", max_length=20, default='무상')
    vendor_name = models.CharField("주거래처", max_length=100, blank=True, null=True)

    # 유효기간
    start_date = models.DateField("시작일자", null=True, blank=True)
    end_date = models.DateField("종료일자", null=True, blank=True)

    # 기타
    drawing_no = models.CharField("도면번호", max_length=50, blank=True, null=True)
    material = models.CharField("재질", max_length=100, blank=True, null=True)
    remark = models.CharField("비고", max_length=200, blank=True, null=True)

    is_active = models.BooleanField("사용여부", default=True)
    is_bom_active = models.BooleanField("BOM사용여부", default=True)

    created_at = models.DateTimeField("등록일시", auto_now_add=True)
    updated_at = models.DateTimeField("수정일시", auto_now=True)

    class Meta:
        verbose_name = "BOM 구성품목"
        verbose_name_plural = "5. BOM 구성품목"
        ordering = ['product', 'seq']
        unique_together = ('product', 'seq', 'child_part_no')  # 동일 모품에 동일 순번/자품번 중복 방지

    def __str__(self):
        return f"{self.product.part_no} → {self.child_part_no} ({self.required_qty} {self.child_unit})"


# -----------------------------------------------------------------------------
# 6. 재고 마감 관리 (Inventory Closing)
# -----------------------------------------------------------------------------
class InventoryClosing(models.Model):
    """
    [WMS] 월별 재고 마감 관리
    - 마감 월(closing_month)을 기준으로 해당 월 이전의 수불 변경을 제한
    - 재고 실사 후 마감 처리하면 해당 월은 수정 불가 (경고 후 관리자만 허용)
    """
    closing_month = models.DateField("마감월", unique=True)  # 매월 1일로 저장 (예: 2025-01-01)
    closed_at = models.DateTimeField("마감 처리일시", auto_now_add=True)
    closed_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, verbose_name="마감 처리자")
    remark = models.CharField("비고", max_length=200, blank=True, null=True)
    is_active = models.BooleanField("활성화", default=True)  # False면 마감 해제

    class Meta:
        verbose_name = "재고 마감"
        verbose_name_plural = "6. 재고 마감"
        ordering = ['-closing_month']

    def __str__(self):
        return f"{self.closing_month.strftime('%Y년 %m월')} 마감"

    @classmethod
    def get_latest_closing(cls):
        """가장 최근 마감월 조회"""
        return cls.objects.filter(is_active=True).order_by('-closing_month').first()

    @classmethod
    def is_date_closed(cls, target_date):
        """
        특정 날짜가 마감된 기간에 속하는지 확인
        - target_date가 마감월 말일 이전이면 True (마감됨)
        """
        from datetime import date
        from calendar import monthrange

        latest = cls.get_latest_closing()
        if not latest:
            return False

        # 마감월의 마지막 날 계산
        closing_year = latest.closing_month.year
        closing_month = latest.closing_month.month
        _, last_day = monthrange(closing_year, closing_month)
        closing_end_date = date(closing_year, closing_month, last_day)

        # target_date를 date 객체로 변환
        if hasattr(target_date, 'date'):
            target_date = target_date.date()

        return target_date <= closing_end_date


# -----------------------------------------------------------------------------
# 7. 재고 실사 기록 (Inventory Check)
# -----------------------------------------------------------------------------
class InventoryCheck(models.Model):
    """
    [WMS] 재고 실사 기록
    - 실사 시점의 시스템 재고와 실제 재고를 비교하여 차이를 기록
    """
    CHECK_STATUS_CHOICES = [
        ('PENDING', '대기'),
        ('MATCHED', '일치'),
        ('ADJUSTED', '조정완료'),
    ]

    closing = models.ForeignKey(InventoryClosing, on_delete=models.CASCADE, null=True, blank=True,
                                 related_name='checks', verbose_name="마감")
    warehouse = models.ForeignKey(Warehouse, on_delete=models.CASCADE, verbose_name="창고")
    part = models.ForeignKey(Part, on_delete=models.CASCADE, verbose_name="품목")
    lot_no = models.DateField("LOT 번호", null=True, blank=True)

    system_qty = models.IntegerField("시스템 재고", default=0)
    actual_qty = models.IntegerField("실사 재고", default=0)
    diff_qty = models.IntegerField("차이수량", default=0)  # actual - system

    status = models.CharField("상태", max_length=20, choices=CHECK_STATUS_CHOICES, default='PENDING')
    checked_at = models.DateTimeField("실사일시", auto_now_add=True)
    checked_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, verbose_name="실사자")
    adjusted_at = models.DateTimeField("조정일시", null=True, blank=True)
    remark = models.CharField("비고", max_length=200, blank=True, null=True)

    class Meta:
        verbose_name = "재고 실사 기록"
        verbose_name_plural = "7. 재고 실사 기록"
        ordering = ['-checked_at']

    def __str__(self):
        return f"[{self.warehouse.code}] {self.part.part_no} 실사: {self.system_qty} → {self.actual_qty}"

    def save(self, *args, **kwargs):
        self.diff_qty = self.actual_qty - self.system_qty
        super().save(*args, **kwargs)


# -----------------------------------------------------------------------------
# 8. 마감 시점 재고 스냅샷 (Inventory Snapshot)
# -----------------------------------------------------------------------------
class InventorySnapshot(models.Model):
    """
    [WMS] 월 마감 시점의 재고 스냅샷
    - 마감 처리 시 현재 재고 상태를 그대로 복사하여 저장
    - 나중에 "N월말 재고가 얼마였지?" 조회 가능
    """
    closing = models.ForeignKey(InventoryClosing, on_delete=models.CASCADE,
                                 related_name='snapshots', verbose_name="마감")
    warehouse = models.ForeignKey(Warehouse, on_delete=models.CASCADE, verbose_name="창고")
    part = models.ForeignKey(Part, on_delete=models.CASCADE, verbose_name="품목")
    lot_no = models.DateField("LOT 번호", null=True, blank=True)
    quantity = models.IntegerField("마감 시점 재고", default=0)

    created_at = models.DateTimeField("생성일시", auto_now_add=True)

    class Meta:
        verbose_name = "마감 재고 스냅샷"
        verbose_name_plural = "8. 마감 재고 스냅샷"
        ordering = ['-closing__closing_month', 'warehouse__code', 'part__part_no']
        # 동일 마감+창고+품목+LOT 중복 방지
        unique_together = ('closing', 'warehouse', 'part', 'lot_no')

    def __str__(self):
        return f"[{self.closing.closing_month.strftime('%Y-%m')}] {self.warehouse.code}/{self.part.part_no}: {self.quantity}"


# -----------------------------------------------------------------------------
# 9. 공정 현품표 (Process Tag) - 중복 스캔 방지
# -----------------------------------------------------------------------------
class ProcessTag(models.Model):
    """
    [WMS] 공정 현품표 발행 및 사용 이력
    - 현품표 발행 시 고유 ID 생성
    - 스캔 시 이미 사용된 태그인지 확인 (경고만, 차단 아님)
    """
    STATUS_CHOICES = [
        ('PRINTED', '발행'),
        ('USED', '사용완료'),
        ('CANCELLED', '취소'),
    ]

    # 고유 식별자 (QR에 포함)
    tag_id = models.CharField("태그ID", max_length=30, unique=True, db_index=True)  # TAG-20260124-0001

    # 품목 정보
    part = models.ForeignKey(Part, on_delete=models.SET_NULL, null=True, blank=True, verbose_name="품목")
    part_no = models.CharField("품번", max_length=50)
    part_name = models.CharField("품명", max_length=200)
    quantity = models.IntegerField("수량")
    lot_no = models.DateField("LOT 번호", null=True, blank=True)

    # 상태 관리
    status = models.CharField("상태", max_length=15, choices=STATUS_CHOICES, default='PRINTED')

    # 발행 정보
    printed_at = models.DateTimeField("발행일시", auto_now_add=True)
    printed_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True,
                                    related_name='tags_printed', verbose_name="발행자")

    # 사용(스캔) 정보
    used_at = models.DateTimeField("최초 사용일시", null=True, blank=True)
    used_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
                                 related_name='tags_used', verbose_name="사용자")
    used_warehouse = models.ForeignKey(Warehouse, on_delete=models.SET_NULL, null=True, blank=True,
                                        verbose_name="사용 창고")
    used_transaction = models.ForeignKey(
        'MaterialTransaction', on_delete=models.SET_NULL,
        null=True, blank=True, related_name='used_tags',
        verbose_name="사용(이동) 트랜잭션"
    )
    scan_count = models.IntegerField("스캔 횟수", default=0)

    # 재고 반영 여부 (스캔 후 ERP 생산출고 동기화 완료 시 True)
    stock_reflected = models.BooleanField("재고반영완료", default=False)

    class Meta:
        verbose_name = "공정 현품표"
        verbose_name_plural = "9. 공정 현품표"
        ordering = ['-printed_at']

    def __str__(self):
        return f"[{self.tag_id}] {self.part_no} x {self.quantity}"

    @classmethod
    def generate_tag_id(cls):
        """고유 태그 ID 생성 (TAG-YYYYMMDD-XXXX)"""
        from django.utils import timezone
        from django.db import transaction, connection
        today = timezone.now().strftime('%Y%m%d')
        prefix = f"TAG-{today}-"

        with transaction.atomic():
            qs = cls.objects.filter(tag_id__startswith=prefix).annotate(
                _len=models.functions.Length('tag_id')).order_by('-_len', '-tag_id')  # 9999 다음 10000
            if connection.vendor != 'sqlite':
                qs = qs.select_for_update()
            last_tag = qs.first()
            if last_tag:
                try:
                    last_seq = int(last_tag.tag_id.split('-')[-1])
                    new_seq = last_seq + 1
                except (ValueError, IndexError):
                    new_seq = 1
            else:
                new_seq = 1
            return f"{prefix}{new_seq:04d}"

    def record_scan(self, user=None, warehouse=None):
        """
        스캔 기록
        Returns: (success: bool, is_first_scan: bool, error_message: str or None)
        - 취소된 태그 → 사용 불가
        - 이미 사용된 태그 → 중복 스캔 차단
        """
        if self.status == 'CANCELLED':
            # 취소된 태그 - 사용 불가
            self.scan_count += 1
            self.save()
            return False, False, f"[사용 불가] 이 현품표({self.tag_id})는 취소된 라벨입니다. 사용할 수 없습니다."

        if self.status == 'PRINTED':
            # 최초 스캔 - 성공
            self.scan_count += 1
            self.status = 'USED'
            self.used_at = timezone.now()
            self.used_by = user
            self.used_warehouse = warehouse
            self.save()
            return True, True, None
        else:
            # 이미 사용된 태그 - 차단
            self.scan_count += 1
            self.save()
            error = f"[중복 스캔 차단] 이 현품표는 이미 {self.used_at.strftime('%Y-%m-%d %H:%M')}에 "
            if self.used_by:
                error += f"'{self.used_by.username}'님이 "
            if self.used_warehouse:
                error += f"'{self.used_warehouse.name}'에서 "
            error += f"사용되었습니다. (시도 횟수: {self.scan_count}회)"
            return False, False, error


class ProcessTagScanLog(models.Model):
    """
    [WMS] 현품표 스캔 이력 (모든 스캔 기록)
    - 중복 스캔 포함 모든 스캔 이력 보관
    """
    tag = models.ForeignKey(ProcessTag, on_delete=models.CASCADE, related_name='scan_logs', verbose_name="현품표")
    scanned_at = models.DateTimeField("스캔일시", auto_now_add=True)
    scanned_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, verbose_name="스캔자")
    warehouse = models.ForeignKey(Warehouse, on_delete=models.SET_NULL, null=True, blank=True, verbose_name="창고")
    is_first_scan = models.BooleanField("최초스캔여부", default=False)
    ip_address = models.GenericIPAddressField("IP주소", null=True, blank=True)
    remark = models.CharField("비고", max_length=200, blank=True)

    class Meta:
        verbose_name = "현품표 스캔 이력"
        verbose_name_plural = "10. 현품표 스캔 이력"
        ordering = ['-scanned_at']

    def __str__(self):
        return f"[{self.tag.tag_id}] {self.scanned_at.strftime('%Y-%m-%d %H:%M')}"


# -----------------------------------------------------------------------------
# 11. 재고조사 세션 (Inventory Check Session / Cycle Count)
# -----------------------------------------------------------------------------
class InventoryCheckSession(models.Model):
    """
    [WMS] 재고조사 세션
    - 창고별 실사를 수행하고 시스템 재고와 비교
    """
    STATUS_CHOICES = [
        ('DRAFT', '준비중'),
        ('IN_PROGRESS', '진행중'),
        ('COMPLETED', '완료'),
        ('CANCELLED', '취소'),
    ]

    # 조사 정보
    check_no = models.CharField("조사번호", max_length=30, unique=True)  # INV-20260125-001
    warehouse = models.ForeignKey(Warehouse, on_delete=models.CASCADE, verbose_name="대상 창고",
                                   related_name='check_sessions')
    check_date = models.DateField("조사일")
    status = models.CharField("상태", max_length=15, choices=STATUS_CHOICES, default='DRAFT')

    # 조사 결과 요약
    total_scanned = models.IntegerField("총 스캔건수", default=0)
    total_matched = models.IntegerField("일치건수", default=0)
    total_discrepancy = models.IntegerField("불일치건수", default=0)

    # 담당자
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True,
                                    related_name='check_sessions_created', verbose_name="생성자")
    completed_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
                                      related_name='check_sessions_completed', verbose_name="완료자")
    completed_at = models.DateTimeField("완료일시", null=True, blank=True)

    remark = models.TextField("비고", blank=True)
    created_at = models.DateTimeField("생성일시", auto_now_add=True)
    updated_at = models.DateTimeField("수정일시", auto_now=True)

    class Meta:
        verbose_name = "재고조사 세션"
        verbose_name_plural = "11. 재고조사 세션"
        ordering = ['-check_date', '-created_at']

    def __str__(self):
        return f"[{self.check_no}] {self.warehouse.name} - {self.check_date}"

    @classmethod
    def generate_check_no(cls):
        """조사번호 생성 (INV-YYYYMMDD-XXX)"""
        today = timezone.now().strftime('%Y%m%d')
        prefix = f"INV-{today}-"
        last = cls.objects.filter(check_no__startswith=prefix).order_by('-check_no').first()
        if last:
            try:
                seq = int(last.check_no.split('-')[-1]) + 1
            except (ValueError, IndexError):
                seq = 1
        else:
            seq = 1
        return f"{prefix}{seq:03d}"

    def update_summary(self):
        """조사 결과 요약 업데이트"""
        items = self.check_items.all()
        self.total_scanned = items.count()
        self.total_matched = items.filter(is_matched=True).count()
        self.total_discrepancy = items.filter(is_matched=False).count()
        self.save(update_fields=['total_scanned', 'total_matched', 'total_discrepancy'])


class InventoryCheckSessionItem(models.Model):
    """
    [WMS] 재고조사 항목 (스캔 내역)
    - 현품표 스캔 시 기록
    """
    check_session = models.ForeignKey(InventoryCheckSession, on_delete=models.CASCADE, related_name='check_items', verbose_name="조사")

    # 스캔 정보
    process_tag = models.ForeignKey(ProcessTag, on_delete=models.SET_NULL, null=True, blank=True,
                                     verbose_name="현품표")
    tag_id = models.CharField("태그ID", max_length=30)

    # 품목 정보 (현품표에서 가져옴)
    part = models.ForeignKey(Part, on_delete=models.SET_NULL, null=True, verbose_name="품목")
    part_no = models.CharField("품번", max_length=50)
    part_name = models.CharField("품명", max_length=200)
    lot_no = models.DateField("LOT번호", null=True, blank=True)

    # 수량 비교
    scanned_qty = models.IntegerField("현품표 수량")  # 현품표에 적힌 수량
    system_qty = models.IntegerField("시스템 수량", default=0)  # MaterialStock 수량
    discrepancy = models.IntegerField("차이", default=0)  # scanned - system
    is_matched = models.BooleanField("일치여부", default=True)

    # 스캔 정보
    scanned_at = models.DateTimeField("스캔일시", auto_now_add=True)
    scanned_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, verbose_name="스캔자")

    remark = models.CharField("비고", max_length=200, blank=True)

    class Meta:
        verbose_name = "재고조사 세션 항목"
        verbose_name_plural = "12. 재고조사 세션 항목"
        ordering = ['-scanned_at']

    def __str__(self):
        status = "✅" if self.is_matched else "⚠️"
        return f"{status} [{self.tag_id}] {self.part_no} x {self.scanned_qty}"


# -----------------------------------------------------------------------------
# 13. 원재료 랙 위치 (Raw Material Rack)
# -----------------------------------------------------------------------------
class RawMaterialRack(models.Model):
    """
    [WMS] 원재료 창고 랙 위치 정의
    - 격자형 레이아웃의 각 칸 정보
    - 예: A-1-1, B-2-5 등
    """
    SECTION_CHOICES = [
        ('3F', '3공장'),
        ('2F', '2공장'),
    ]

    section = models.CharField("구역", max_length=10, choices=SECTION_CHOICES, default='3F')
    position_code = models.CharField("위치코드", max_length=20, db_index=True)  # A-1-1, B-2-5 (구역별 unique)
    row_label = models.CharField("행 라벨", max_length=10)  # A, B
    row_num = models.IntegerField("행 번호", default=1)  # 1, 2, 3
    col_num = models.IntegerField("열 번호", default=1)  # 1, 2, 3...

    # 배치된 품목 (null이면 빈 칸)
    part = models.ForeignKey(Part, on_delete=models.SET_NULL, null=True, blank=True,
                              verbose_name="배치 품목", related_name='rack_positions')

    display_order = models.IntegerField("표시순서", default=0)
    is_active = models.BooleanField("사용여부", default=True)
    display_adjustment = models.IntegerField("표시재고 보정값", null=True, blank=True,
                                             help_text="감사모드 시 실재고에 더할 보정값(kg). 양수=증가, 음수=감소")

    created_at = models.DateTimeField("생성일시", auto_now_add=True)
    updated_at = models.DateTimeField("수정일시", auto_now=True)

    class Meta:
        verbose_name = "원재료 랙 위치"
        verbose_name_plural = "13. 원재료 랙 위치"
        ordering = ['section', 'row_label', '-row_num', '-col_num']
        unique_together = [['section', 'position_code']]  # 구역별로 위치코드 unique

    def __str__(self):
        part_info = f" - {self.part.part_no}" if self.part else " (빈칸)"
        return f"[{self.get_section_display()}] {self.position_code}{part_info}"


# -----------------------------------------------------------------------------
# 14. 원재료 품목 설정 (Raw Material Setting)
# -----------------------------------------------------------------------------
class RawMaterialSetting(models.Model):
    """
    [WMS] 원재료 품목별 설정
    - 안전재고, 보관기간 등 품목별 관리 설정
    """
    part = models.OneToOneField(Part, on_delete=models.CASCADE, verbose_name="품목",
                                 related_name='raw_material_setting')

    safety_stock = models.IntegerField("안전재고", default=0, help_text="이 수량 이하면 경고")
    warning_stock = models.IntegerField("경고재고", default=0, help_text="이 수량 이하면 주의 (안전재고보다 높게)")

    shelf_life_days = models.IntegerField("보관기간(일)", default=365, help_text="입고일로부터 유효기간")
    unit_weight = models.DecimalField("단위중량(kg)", max_digits=10, decimal_places=2, default=25,
                                       help_text="포대당 중량 (기본 25kg)")
    LABEL_UNIT_CHOICES = [('PACKAGE', '포대'), ('PALLET', '파렛트')]
    label_unit = models.CharField("라벨 단위", max_length=10, choices=LABEL_UNIT_CHOICES, default='PACKAGE',
                                  help_text="파렛트: 파렛트 라벨만 발행하고 포대 라벨은 발행하지 않음")

    remark = models.TextField("비고", blank=True)

    created_at = models.DateTimeField("생성일시", auto_now_add=True)
    updated_at = models.DateTimeField("수정일시", auto_now=True)

    class Meta:
        verbose_name = "원재료 품목 설정"
        verbose_name_plural = "14. 원재료 품목 설정"

    def __str__(self):
        return f"{self.part.part_no} - 안전재고: {self.safety_stock}, 보관: {self.shelf_life_days}일"


# -----------------------------------------------------------------------------
# 15. 원재료 QR 라벨 (Raw Material Label)
# -----------------------------------------------------------------------------
class RawMaterialLabel(models.Model):
    """
    [WMS] 원재료 QR 라벨 발행 이력
    - 입고 시 포대별 QR 라벨 발행
    - 각 라벨은 고유 ID를 가짐
    """
    STATUS_CHOICES = [
        ('PRINTED', '발행'),
        ('INSTOCK', '재고'),
        ('USED', '소진'),
        ('CANCELLED', '취소'),
        ('EXPIRED', '유효기간만료'),
        ('DISPOSED', '폐기'),
    ]

    LABEL_TYPE_CHOICES = [
        ('PACKAGE', '포장'),
        ('PALLET', '파렛트'),
    ]

    # 고유 라벨 ID
    label_id = models.CharField("라벨ID", max_length=30, unique=True, db_index=True)  # RM-20260207-0001 / PLT-20260207-0001
    label_type = models.CharField("라벨유형", max_length=10, choices=LABEL_TYPE_CHOICES, default='PACKAGE')

    # 품목 정보
    part = models.ForeignKey(Part, on_delete=models.CASCADE, verbose_name="품목")
    part_no = models.CharField("품번", max_length=50)
    part_name = models.CharField("품명", max_length=200)

    # LOT 및 수량
    UNIT_CHOICES = [
        ('KG', 'kg'),
        ('EA', 'EA'),
        ('L', 'L'),
        ('M', 'm'),
    ]
    lot_no = models.DateField("LOT번호(입고일)")
    quantity = models.DecimalField("수량", max_digits=10, decimal_places=2, default=25)
    unit = models.CharField("단위", max_length=5, choices=UNIT_CHOICES, default='KG')

    # 유효기간
    expiry_date = models.DateField("유효기간", null=True, blank=True)

    # 입고 정보
    incoming_transaction = models.ForeignKey(MaterialTransaction, on_delete=models.SET_NULL,
                                              null=True, blank=True, related_name='incoming_labels',
                                              verbose_name="입고 트랜잭션")
    vendor = models.ForeignKey(Vendor, on_delete=models.SET_NULL, null=True, blank=True, verbose_name="거래처")

    # 상태 관리
    status = models.CharField("상태", max_length=15, choices=STATUS_CHOICES, default='PRINTED')

    # 현재 위치
    current_rack = models.ForeignKey(RawMaterialRack, on_delete=models.SET_NULL, null=True, blank=True,
                                      verbose_name="현재 위치")
    # 라벨이 놓인 창고: 상태는 위치(창고)와 소진으로만 판단한다 (투입 개념 없음)
    warehouse = models.ForeignKey(Warehouse, on_delete=models.SET_NULL, null=True, blank=True,
                                  related_name='raw_labels', verbose_name="창고")

    # 발행 정보
    printed_at = models.DateTimeField("발행일시", auto_now_add=True)
    printed_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True,
                                    related_name='rawmaterial_labels_printed', verbose_name="발행자")

    # 사용(출고) 정보
    used_at = models.DateTimeField("사용일시", null=True, blank=True)
    used_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
                                 related_name='rawmaterial_labels_used', verbose_name="사용자")
    used_transaction = models.ForeignKey(MaterialTransaction, on_delete=models.SET_NULL,
                                          null=True, blank=True, related_name='used_labels',
                                          verbose_name="사용(이동) 트랜잭션")

    class Meta:
        verbose_name = "원재료 QR 라벨"
        verbose_name_plural = "15. 원재료 QR 라벨"
        ordering = ['-printed_at']

    def __str__(self):
        return f"[{self.label_id}] {self.part_no} / {self.lot_no} / {self.quantity}{self.get_unit_display()}"

    def save(self, *args, **kwargs):
        # 새 라벨은 그 LOT 재고가 있는 창고(원재료창고 3200 우선)에 둔다.
        if self._state.adding and self.warehouse_id is None:
            from .labels import initial_warehouse
            self.warehouse = initial_warehouse(self)
        super().save(*args, **kwargs)

    @classmethod
    def generate_label_id(cls):
        """고유 라벨 ID 생성 (RM-YYYYMMDD-XXXX)"""
        from django.db import transaction, connection
        today = timezone.now().strftime('%Y%m%d')
        prefix = f"RM-{today}-"

        with transaction.atomic():
            qs = cls.objects.filter(label_id__startswith=prefix).annotate(
                _len=models.functions.Length('label_id')).order_by('-_len', '-label_id')  # 9999 다음 10000
            if connection.vendor != 'sqlite':
                qs = qs.select_for_update()
            last_label = qs.first()
            if last_label:
                try:
                    last_seq = int(last_label.label_id.split('-')[-1])
                    new_seq = last_seq + 1
                except (ValueError, IndexError):
                    new_seq = 1
            else:
                new_seq = 1
            return f"{prefix}{new_seq:04d}"

    @classmethod
    def generate_pallet_label_id(cls):
        """파렛트 라벨 ID 생성 (PLT-YYYYMMDD-XXXX)"""
        from django.db import transaction, connection
        today = timezone.now().strftime('%Y%m%d')
        prefix = f"PLT-{today}-"

        with transaction.atomic():
            qs = cls.objects.filter(label_id__startswith=prefix).annotate(
                _len=models.functions.Length('label_id')).order_by('-_len', '-label_id')  # 9999 다음 10000
            if connection.vendor != 'sqlite':
                qs = qs.select_for_update()
            last_label = qs.first()
            if last_label:
                try:
                    last_seq = int(last_label.label_id.split('-')[-1])
                    new_seq = last_seq + 1
                except (ValueError, IndexError):
                    new_seq = 1
            else:
                new_seq = 1
            return f"{prefix}{new_seq:04d}"

    def is_expired(self):
        """유효기간 만료 여부 확인"""
        if self.expiry_date:
            return timezone.now().date() > self.expiry_date
        return False


# -----------------------------------------------------------------------------
# 16. WMS 전역 설정 (WMS Config) - 싱글톤
# -----------------------------------------------------------------------------
class WMSConfig(models.Model):
    """
    [WMS] 전역 설정 - 싱글톤 (pk=1 고정)
    감사모드 등 시스템 전역 설정
    """
    show_expiry_references = models.BooleanField('유효기간 이력 ERP/SCM·수불번호 표시', default=True)
    expiry_display_revision = models.PositiveIntegerField('유효기간 표시 설정 버전', default=0)

    hide_scan_history = models.BooleanField('기간별 투입이력 숨기기', default=False)
    scan_history_hide_from = models.DateField('투입이력 숨김 시작일', null=True, blank=True)
    scan_history_hide_to = models.DateField('투입이력 숨김 종료일', null=True, blank=True)

    audit_mode = models.BooleanField("감사모드", default=False,
                                      help_text="ON이면 레이아웃에 오버라이드 수량 표시")
    audit_mode_changed_at = models.DateTimeField("감사모드 변경일시", null=True, blank=True)
    audit_mode_changed_by = models.ForeignKey(
        'auth.User', on_delete=models.SET_NULL, null=True, blank=True,
        verbose_name="감사모드 변경자"
    )

    class Meta:
        verbose_name = "WMS 전역 설정"
        verbose_name_plural = "16. WMS 전역 설정"

    def __str__(self):
        return f"WMS 설정 (감사모드: {'ON' if self.audit_mode else 'OFF'})"

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)

    @classmethod
    def get_config(cls):
        config, _ = cls.objects.get_or_create(pk=1)
        return config


# =============================================================================
# 17. 성형 가동률 관리
# =============================================================================

MOLDING_LOSS_CATEGORIES = [
    ('계획정지', '계획정지'),
    ('생산종료', '생산종료'),
    ('식사휴식', '식사/휴식'),
    ('청소', '청소'),
    ('인원부족', '인원부족'),
    ('금형예열', '금형예열'),
    ('금형수리', '금형수리'),
    ('기종변경', '기종변경'),
    ('기타', '기타'),
    ('재료결품', '재료결품'),
    ('재료건조', '재료건조'),
    ('품질이상', '품질이상'),
    ('설비고장', '설비고장'),
    ('자재부족', '자재부족'),
    ('TRY', 'TRY'),
]

# 관리LOSS: 설비부하시간 산출 시 차감 (계획정지/생산종료/식사휴식/청소)
MOLDING_MGMT_LOSS = {'계획정지', '생산종료', '식사휴식', '청소'}
# 시간LOSS: 설비가동률 산출 시 차감 (나머지 전부)


class MoldingMachine(models.Model):
    """성형기 마스터"""
    code = models.CharField("호기", max_length=20, unique=True)  # M101
    tonnage = models.IntegerField("톤수", default=0)  # 60, 110, 130...
    line = models.CharField("라인", max_length=20, blank=True)  # 1 LINE
    is_active = models.BooleanField("사용여부", default=True)

    class Meta:
        verbose_name = "성형기"
        verbose_name_plural = "17. 성형기 마스터"
        ordering = ['code']

    def __str__(self):
        return f"{self.code} ({self.tonnage}t)"


class MoldingWorkSetting(models.Model):
    """월별 근무시간 기준 설정"""
    year = models.IntegerField("년도")
    month = models.IntegerField("월")
    day_shift_minutes = models.IntegerField("주간 기준시간(분)", default=670)
    night_shift_minutes = models.IntegerField("야간 기준시간(분)", default=770)
    work_days = models.IntegerField("근무일수", default=20)

    class Meta:
        verbose_name = "성형 근무 설정"
        verbose_name_plural = "17. 성형 근무 설정"
        unique_together = ['year', 'month']

    def __str__(self):
        return f"{self.year}년 {self.month}월 (주간{self.day_shift_minutes}분/야간{self.night_shift_minutes}분)"

    @classmethod
    def get_setting(cls, year, month):
        try:
            return cls.objects.get(year=year, month=month)
        except cls.DoesNotExist:
            return cls(year=year, month=month, work_days=cls.calc_weekdays(year, month))

    @staticmethod
    def calc_weekdays(year, month):
        """해당 월의 평일(월~금) 수 계산"""
        import calendar
        cal = calendar.Calendar()
        return sum(1 for d in cal.itermonthdays2(year, month) if d[0] != 0 and d[1] < 5)


class MoldingDailyRecord(models.Model):
    """성형기 일별 가동 기록 (호기+일자 단위, 주야간 합산)"""
    machine = models.ForeignKey(MoldingMachine, on_delete=models.CASCADE, related_name='daily_records')
    date = models.DateField("일자")
    status = models.CharField("가동구분", max_length=10, default='비가동')  # 가동/비가동
    operating_minutes = models.IntegerField("가동시간(분)", default=0)
    loss_minutes = models.IntegerField("유실시간(분)", default=0)
    base_minutes = models.IntegerField("기준시간(분)", default=0)  # 부하시간 기준
    work_minutes = models.IntegerField("실가동시간(분)", default=0)  # ERP workTm 합산
    utilization_rate = models.FloatField("설비가동률(%)", default=0)
    time_rate = models.FloatField("시간가동률(%)", default=0)
    product_part_no = models.CharField("생산품번", max_length=500, blank=True)
    product_qty = models.IntegerField("생산수량", default=0)
    defect_qty = models.IntegerField("불량수량", default=0)
    shift = models.CharField("근무구분", max_length=10, choices=[('주간', '주간'), ('야간', '야간')], default='주간')
    erp_synced = models.BooleanField("ERP동기화여부", default=False)
    input_completed = models.BooleanField("입력완료", default=False)
    input_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)
    input_at = models.DateTimeField("입력일시", null=True, blank=True)

    class Meta:
        verbose_name = "성형 일별 가동기록"
        verbose_name_plural = "17. 성형 일별 가동기록"
        unique_together = ['machine', 'date', 'shift']
        ordering = ['-date', 'machine']

    def __str__(self):
        return f"{self.machine.code} {self.date}"

    def calculate_rates(self):
        """
        유실시간 → 가동률 자동 계산 (일별 단위)
        일별: 설비가동률 = 시간가동률 = (기준시간 - 유실시간) / 기준시간
        월 누계에서 차이 발생:
          설비가동률 분모 = 부하시간 (가동일 × 기준시간)
          시간가동률 분모 = 근무시간 (전체 근무일 × 기준시간)
        """
        self.loss_minutes = sum(d.minutes for d in self.loss_details.all())
        self.operating_minutes = max(self.base_minutes - self.loss_minutes, 0)

        if self.base_minutes > 0:
            rate = round(self.operating_minutes / self.base_minutes * 100, 1)
            self.utilization_rate = rate
            self.time_rate = rate  # 일별로는 동일, 월 누계에서 뷰가 분모 다르게 계산
        else:
            self.utilization_rate = 0
            self.time_rate = 0


class MoldingLossDetail(models.Model):
    """성형기 유실 상세 (사유별)"""
    record = models.ForeignKey(MoldingDailyRecord, on_delete=models.CASCADE, related_name='loss_details')
    category = models.CharField("유실사유", max_length=30, choices=MOLDING_LOSS_CATEGORIES)
    minutes = models.IntegerField("시간(분)", default=0)

    class Meta:
        verbose_name = "유실 상세"
        verbose_name_plural = "17. 유실 상세"

    def __str__(self):
        return f"{self.record} - {self.category}: {self.minutes}분"


class MoldingProductDetail(models.Model):
    """성형기 품번별 생산 실적 (ERP 동기화)"""
    record = models.ForeignKey(MoldingDailyRecord, on_delete=models.CASCADE, related_name='product_details')
    item_cd = models.CharField("품번", max_length=30)
    item_nm = models.CharField("품명", max_length=100, blank=True)
    good_qty = models.IntegerField("양품수량", default=0)
    bad_qty = models.IntegerField("불량수량", default=0)

    class Meta:
        verbose_name = "품번별 생산실적"
        verbose_name_plural = "17. 품번별 생산실적"
        unique_together = ('record', 'item_cd')

    def __str__(self):
        return f"{self.record} - {self.item_cd}: 양품{self.good_qty}/불량{self.bad_qty}"

    @property
    def total_qty(self):
        return self.good_qty + self.bad_qty


class MoldingERPSyncLog(models.Model):
    """ERP 생산입고 동기화 이력"""
    year = models.IntegerField("년도")
    month = models.IntegerField("월")
    synced_at = models.DateTimeField("동기화일시", auto_now_add=True)
    synced_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True)
    record_count = models.IntegerField("동기화건수", default=0)
    machine_count = models.IntegerField("가동호기수", default=0)
    message = models.TextField("메시지", blank=True)

    class Meta:
        verbose_name = "ERP 동기화 이력"
        verbose_name_plural = "17. ERP 동기화 이력"
        ordering = ['-synced_at']

    def __str__(self):
        return f"{self.year}년 {self.month}월 ({self.record_count}건)"


class MoldingUploadLog(models.Model):
    """엑셀 업로드 이력 (레거시)"""
    year = models.IntegerField("년도")
    month = models.IntegerField("월")
    uploaded_at = models.DateTimeField("업로드일시", auto_now_add=True)
    uploaded_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True)
    record_count = models.IntegerField("등록건수", default=0)
    file_name = models.CharField("파일명", max_length=200, blank=True)

    class Meta:
        verbose_name = "가동률 업로드 이력"
        verbose_name_plural = "17. 가동률 업로드 이력"

    def __str__(self):
        return f"{self.year}년 {self.month}월 ({self.record_count}건)"


# -----------------------------------------------------------------------------
# 18. 성형 마스터 (Molding Master)
# -----------------------------------------------------------------------------
class MoldingMaster(models.Model):
    """성형 마스터 - 사출 성형 생산조건 기준정보"""
    MOLD_TYPE_CHOICES = [('단일', '단일'), ('패밀리', '패밀리')]
    MATERIAL_TYPE_CHOICES = [('재료1', '재료1'), ('M/B', 'M/B'), ('재료2', '재료2')]
    GATE_TYPE_CHOICES = [('자동', '자동'), ('분리', '분리'), ('수동(G/CUT)', '수동(G/CUT)')]

    part_no = models.CharField("품번", max_length=50, db_index=True)
    part_name = models.CharField("품명", max_length=200, blank=True)
    item_group = models.CharField("품목", max_length=50, blank=True, db_index=True)
    mold_type = models.CharField("금형구분", max_length=10, choices=MOLD_TYPE_CHOICES, blank=True)
    material_type = models.CharField("재료구분", max_length=10, choices=MATERIAL_TYPE_CHOICES, blank=True)
    material_part_no = models.CharField("재료품번", max_length=50, blank=True, db_index=True)
    material_name = models.CharField("재료품명", max_length=200, blank=True)
    machine = models.ForeignKey(MoldingMachine, on_delete=models.SET_NULL, null=True, blank=True, verbose_name="설비호기", related_name='molding_masters')
    machine_tonnage = models.IntegerField("설비톤수", default=0)
    cycle_time = models.DecimalField("CT(초)", max_digits=8, decimal_places=2, default=0)
    cavity = models.IntegerField("캐비티수", default=0)
    shot_time = models.DecimalField("ST", max_digits=8, decimal_places=2, default=0)
    gate_type = models.CharField("게이트", max_length=20, choices=GATE_TYPE_CHOICES, blank=True)
    hot_runner_time = models.DecimalField("HT", max_digits=8, decimal_places=2, default=0)
    product_weight = models.DecimalField("제품중량(g)", max_digits=10, decimal_places=4, default=0)
    tolerance = models.DecimalField("공차", max_digits=10, decimal_places=4, default=0)
    runner_weight = models.DecimalField("런너중량(g)", max_digits=10, decimal_places=4, default=0)
    total_material = models.DecimalField("총소요량(g)", max_digits=10, decimal_places=4, default=0)
    erp_qty = models.DecimalField("ERP수량(kg)", max_digits=12, decimal_places=6, default=0)
    remark = models.TextField("비고", blank=True)
    created_at = models.DateTimeField("등록일", auto_now_add=True)
    updated_at = models.DateTimeField("수정일", auto_now=True)
    updated_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)

    class Meta:
        verbose_name = "성형 마스터"
        verbose_name_plural = "17. 성형 마스터"
        ordering = ['part_no', 'material_type']
        unique_together = ['part_no', 'material_type']

    def __str__(self):
        return f"{self.part_no} ({self.material_type})"


# -----------------------------------------------------------------------------
# 18. 금형 MT(정비) 관리
# -----------------------------------------------------------------------------
class MoldMTSetting(models.Model):
    """MT 기준 설정 (재료별 등급별 기준숏트수)"""
    material_type = models.CharField("재료구분", max_length=30)  # ABS, PC, POM...
    grade_a = models.IntegerField("A등급 기준", default=40000)
    grade_b = models.IntegerField("B등급 기준", default=40000)
    grade_c = models.IntegerField("C등급 기준", default=40000)
    grade_d = models.IntegerField("D등급 기준", default=30000)
    grade_e = models.IntegerField("E등급 기준", default=30000)

    class Meta:
        verbose_name = "MT 기준 설정"
        verbose_name_plural = "18. MT 기준 설정"
        ordering = ['material_type']

    def __str__(self):
        return self.material_type

    def get_interval(self, grade):
        return getattr(self, f'grade_{grade.lower()}', 30000)


class MoldMaster(models.Model):
    """금형 마스터 - 금형 수명 관리"""
    GRADE_CHOICES = [('A','A'),('B','B'),('C','C'),('D','D'),('E','E')]

    item_group = models.CharField("기종(전체)", max_length=50, blank=True, db_index=True)
    item_group_detail = models.CharField("기종(세부)", max_length=50, blank=True)
    mold_name = models.CharField("금형명", max_length=200)
    part_no = models.CharField("부품번호", max_length=50, db_index=True)
    transfer_date = models.CharField("이관일자", max_length=20, blank=True)
    transfer_from = models.CharField("이관처", max_length=50, blank=True)
    guarantee_shots = models.IntegerField("보증수명(숏)", default=1000000)
    cv_count = models.IntegerField("C/V수", default=1)
    material_type = models.CharField("재료구분", max_length=30, blank=True)
    total_shots_prev = models.IntegerField("총사용숏트수(이전)", default=0)
    grade = models.CharField("등급", max_length=1, choices=GRADE_CHOICES, blank=True)
    last_mt_shots = models.IntegerField("최근MT시점 누적숏트", default=0)
    is_active = models.BooleanField("사용여부", default=True)
    remark = models.TextField("비고", blank=True)
    created_at = models.DateTimeField("등록일", auto_now_add=True)
    updated_at = models.DateTimeField("수정일", auto_now=True)

    class Meta:
        verbose_name = "금형 마스터"
        verbose_name_plural = "18. 금형 마스터"
        ordering = ['item_group', 'part_no']

    def __str__(self):
        return f"{self.part_no} ({self.mold_name})"

    @property
    def total_shots(self):
        """총 누적 숏트수 = 이전 + 월별 이력 합"""
        monthly = self.shot_records.aggregate(total=models.Sum('shots'))['total'] or 0
        return self.total_shots_prev + monthly

    @property
    def remaining_shots(self):
        """잔량 = 보증수명 - 누적"""
        return self.guarantee_shots - self.total_shots

    @property
    def shots_since_last_mt(self):
        """최근 MT 이후 숏트수 (음수 방지: ERP 재동기화로 누적이 줄어든 경우 0)"""
        return max(self.total_shots - self.last_mt_shots, 0)

    @property
    def mt_interval(self):
        """MT 주기 (기준숏트수): DB 설정 조회, 없으면 A=50000/B=30000"""
        if self.grade:
            try:
                s = MoldMTSetting.objects.get(material_type=self.grade.upper())
                return s.grade_a
            except MoldMTSetting.DoesNotExist:
                pass
            return {'A': 50000, 'B': 30000}.get(self.grade.upper(), 30000)
        return 30000

    @property
    def mt_progress_pct(self):
        """MT 진행률 (%)"""
        interval = self.mt_interval
        if interval <= 0:
            return 0
        return min(round(self.shots_since_last_mt / interval * 100, 1), 100)

    @property
    def is_mt_due(self):
        """MT 필요 여부"""
        return self.shots_since_last_mt >= self.mt_interval

    @property
    def is_over_guarantee(self):
        """보증수명 초과"""
        return self.total_shots > self.guarantee_shots


class MoldShotRecord(models.Model):
    """금형 월별 숏트수 이력"""
    SOURCE_CHOICES = [('EXCEL', '엑셀'), ('ERP', 'ERP')]

    mold = models.ForeignKey(MoldMaster, on_delete=models.CASCADE, related_name='shot_records')
    year = models.IntegerField("년도")
    month = models.IntegerField("월")
    shots = models.IntegerField("숏트수", default=0)
    source = models.CharField("소스", max_length=10, choices=SOURCE_CHOICES, default='EXCEL')

    class Meta:
        verbose_name = "숏트수 이력"
        verbose_name_plural = "18. 숏트수 이력"
        unique_together = ['mold', 'year', 'month']
        ordering = ['year', 'month']

    def __str__(self):
        return f"{self.mold.part_no} {self.year}/{self.month}: {self.shots}"


class MoldMTLog(models.Model):
    """MT 완료 이력"""
    mold = models.ForeignKey(MoldMaster, on_delete=models.CASCADE, related_name='mt_logs')
    mt_date = models.DateField("MT일자")
    accumulated_shots = models.IntegerField("MT시점 누적숏트", default=0)
    description = models.TextField("작업내용", blank=True)
    performed_by = models.CharField("담당자", max_length=50, blank=True)
    created_at = models.DateTimeField("등록일", auto_now_add=True)

    class Meta:
        verbose_name = "MT 이력"
        verbose_name_plural = "18. MT 이력"
        ordering = ['-mt_date']

    def __str__(self):
        return f"{self.mold.part_no} MT {self.mt_date}"


# 금형 수리유형 선택지
MOLD_REPAIR_TYPES = [
    ('BURR', 'BURR'), ('미각기', '미각기'), ('가즈리', '가즈리'),
    ('제품박힘', '제품박힘'), ('놀림', '놀림'), ('파손', '파손'),
    ('설변개선', '설변개선'), ('멘트요정', '멘트요정'), ('안정화', '안정화'),
    ('기타', '기타'),
]

MOLD_REPAIR_STATUS = [
    ('REQUESTED', '의뢰등록'),
    ('RECEIVED', '접수'),
    ('IN_PROGRESS', '수리중'),
    ('COMPLETED', '완료'),
]

MOLD_REPAIR_PRIORITY = [
    ('A', 'A (긴급)'),
    ('B', 'B (보통)'),
    ('C', 'C (낮음)'),
]


class MoldRepairRequest(models.Model):
    """금형 수리 의뢰 + 수리 이력 통합"""
    # ─── 의뢰 정보 ───
    mold = models.ForeignKey(MoldMaster, on_delete=models.CASCADE, related_name='repair_requests',
                             null=True, blank=True)
    part_no = models.CharField("품번", max_length=50, db_index=True)
    mold_name = models.CharField("금형명", max_length=200, blank=True)
    item_group = models.CharField("품목", max_length=50, blank=True)
    priority = models.CharField("중요도", max_length=1, choices=MOLD_REPAIR_PRIORITY, default='B')
    status = models.CharField("진행상태", max_length=20, choices=MOLD_REPAIR_STATUS, default='REQUESTED')

    # 의뢰 내용
    request_content = models.TextField("의뢰내용")
    repair_types = models.CharField("수리유형", max_length=200, blank=True,
                                    help_text="콤마 구분: BURR,미각기,파손 등")
    requested_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True,
                                     related_name='mold_repair_requests', verbose_name="의뢰자")
    requested_at = models.DateTimeField("의뢰일시", auto_now_add=True)

    # ─── 일정 ───
    received_date = models.DateField("접수일", null=True, blank=True)
    repair_request_date = models.DateField("수리요청일", null=True, blank=True)
    expected_date = models.DateField("완료예정일", null=True, blank=True)
    completed_date = models.DateField("완료일", null=True, blank=True)

    # ─── 수리 내용 (금형팀 입력) ───
    repair_content = models.TextField("수리내용", blank=True)
    repair_by = models.CharField("수리담당자", max_length=50, blank=True)

    # 사내수리 (HR) - 각 공정별 시간
    hr_milling = models.DecimalField("밀링", max_digits=5, decimal_places=1, default=0)
    hr_lathe = models.DecimalField("선반", max_digits=5, decimal_places=1, default=0)
    hr_grinding = models.DecimalField("연마", max_digits=5, decimal_places=1, default=0)
    hr_welding = models.DecimalField("사내용접", max_digits=5, decimal_places=1, default=0)
    hr_high_speed = models.DecimalField("고속가공기", max_digits=5, decimal_places=1, default=0)
    hr_edm = models.DecimalField("방전", max_digits=5, decimal_places=1, default=0)
    hr_wire = models.DecimalField("WIRE", max_digits=5, decimal_places=1, default=0)
    hr_mt = models.DecimalField("M/T", max_digits=5, decimal_places=1, default=0)
    hr_polishing = models.DecimalField("사상", max_digits=5, decimal_places=1, default=0)
    hr_assembly = models.DecimalField("조립", max_digits=5, decimal_places=1, default=0)
    hr_other = models.DecimalField("기타HR", max_digits=5, decimal_places=1, default=0)

    # 외주금액 (원)
    cost_welding = models.IntegerField("외주용접", default=0)
    cost_tapping = models.IntegerField("탭핑", default=0)
    cost_milpin = models.IntegerField("밀핀", default=0)
    cost_purchase = models.IntegerField("구매품", default=0)
    cost_outsource = models.IntegerField("외주가공", default=0)

    # 기타
    shot_count = models.IntegerField("SHOT수", default=0)
    first_article = models.CharField("초물확인", max_length=20, blank=True)
    ng_content = models.TextField("NG내용 및 비고", blank=True)

    created_at = models.DateTimeField("등록일", auto_now_add=True)
    updated_at = models.DateTimeField("수정일", auto_now=True)

    class Meta:
        verbose_name = "금형 수리 의뢰"
        verbose_name_plural = "19. 금형 수리 의뢰"
        ordering = ['-requested_at']

    def __str__(self):
        return f"[{self.get_status_display()}] {self.part_no} - {self.request_content[:30]}"

    @property
    def total_hr(self):
        """사내수리 총 작업시간"""
        return float(
            self.hr_milling + self.hr_lathe + self.hr_grinding + self.hr_welding +
            self.hr_high_speed + self.hr_edm + self.hr_wire + self.hr_mt +
            self.hr_polishing + self.hr_assembly + self.hr_other
        )

    @property
    def total_outsource_cost(self):
        """외주 비용총액"""
        return self.cost_welding + self.cost_tapping + self.cost_milpin + self.cost_purchase + self.cost_outsource

    @property
    def repair_type_list(self):
        """수리유형 리스트"""
        return [t.strip() for t in self.repair_types.split(',') if t.strip()] if self.repair_types else []


# -----------------------------------------------------------------------------
# 20. 재료 이동 요청 (Material Transfer Request)
# -----------------------------------------------------------------------------
class MaterialTransferRequest(models.Model):
    STATUS_CHOICES = [
        ('PENDING', '대기중'),
        ('PARTIAL', '부분승인'),
        ('APPROVED', '승인완료'),
        ('REJECTED', '반려'),
        ('CANCELLED', '취소'),
    ]

    request_no = models.CharField("요청번호", max_length=30, unique=True, db_index=True)
    status = models.CharField("상태", max_length=15, choices=STATUS_CHOICES, default='PENDING', db_index=True)
    remark = models.TextField("신청사유", blank=True)

    requested_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True,
        related_name='transfer_requests', verbose_name="신청자"
    )
    requested_at = models.DateTimeField("신청일시", auto_now_add=True)

    warehouse_from = models.ForeignKey(
        Warehouse, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='transfer_from_requests', verbose_name="출고창고"
    )
    warehouse_to = models.ForeignKey(
        Warehouse, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='transfer_to_requests', verbose_name="이동창고"
    )

    approved_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='approved_transfer_requests', verbose_name="승인자"
    )
    approved_at = models.DateTimeField("승인일시", null=True, blank=True)
    reject_reason = models.TextField("반려사유", blank=True)

    created_at = models.DateTimeField("등록일시", auto_now_add=True)
    updated_at = models.DateTimeField("수정일시", auto_now=True)

    class Meta:
        verbose_name = "재료 이동 요청"
        verbose_name_plural = "20. 재료 이동 요청"
        ordering = ['-created_at']

    def __str__(self):
        return f"[{self.get_status_display()}] {self.request_no}"

    @classmethod
    def generate_request_no(cls):
        today = timezone.now().strftime('%Y%m%d')
        prefix = f"TRR-{today}-"
        last = cls.objects.filter(request_no__startswith=prefix).order_by('-request_no').first()
        if last:
            try:
                seq = int(last.request_no.split('-')[-1]) + 1
            except (ValueError, IndexError):
                seq = 1
        else:
            seq = 1
        return f"{prefix}{seq:04d}"


class MaterialTransferRequestLine(models.Model):
    request = models.ForeignKey(
        MaterialTransferRequest, on_delete=models.CASCADE,
        related_name='lines', verbose_name="이동요청"
    )
    part = models.ForeignKey(Part, on_delete=models.CASCADE, verbose_name="품목")
    requested_qty = models.IntegerField("신청수량")
    remark = models.TextField("비고", blank=True)

    # 승인 시 채워짐
    lot_no = models.DateField("승인 LOT", null=True, blank=True)
    approved_qty = models.DecimalField("승인수량", max_digits=20, decimal_places=4, null=True, blank=True)
    transfer_transaction = models.ForeignKey(
        MaterialTransaction, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='origin_request_lines', verbose_name="이동 트랜잭션"
    )

    class Meta:
        ordering = ['pk']
        verbose_name = "재료 이동 요청 항목"
        verbose_name_plural = "재료 이동 요청 항목"

    def __str__(self):
        return f"{self.request.request_no} {self.part.part_no} x {self.requested_qty}"


class TransferRequestApprover(models.Model):
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='transfer_approver',
                                verbose_name="승인자")
    added_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
                                 related_name='+', verbose_name="등록자")
    added_at = models.DateTimeField("등록일시", auto_now_add=True)

    class Meta:
        verbose_name = "이동요청 승인권한자"
        verbose_name_plural = "이동요청 승인권한자"

    def __str__(self):
        return self.user.get_full_name() or self.user.username


# -----------------------------------------------------------------------------
# 발주 요청 (Purchase Order Request)
# -----------------------------------------------------------------------------
class PurchaseOrderRequest(models.Model):
    STATUS_CHOICES = [
        ('PENDING',      '승인 대기'),
        ('APPROVED',     '승인'),
        ('IN_PROGRESS',  '발주진행중'),
        ('COMPLETED',    '입고완료'),
        ('CANCELLED',    '취소'),
    ]

    request_no       = models.CharField("신청번호", max_length=30, unique=True, db_index=True)
    status           = models.CharField("상태", max_length=15, choices=STATUS_CHOICES, default='PENDING', db_index=True)

    # 품목 (스냅샷 — 품목 삭제돼도 이력 보존)
    part             = models.ForeignKey('orders.Part', on_delete=models.SET_NULL, null=True, related_name='purchase_requests', verbose_name="품목")
    part_no          = models.CharField("품번", max_length=100)
    part_name        = models.CharField("품명", max_length=200)
    unit             = models.CharField("단위", max_length=20, default='EA')
    vendor_name      = models.CharField("거래처", max_length=200, blank=True)

    # 신청 시점 재고 스냅샷
    current_qty      = models.DecimalField("신청 시 현재고", max_digits=15, decimal_places=2, default=0)
    safety_stock_qty = models.DecimalField("안전재고", max_digits=15, decimal_places=2, default=0)
    shortage_qty     = models.DecimalField("부족수량", max_digits=15, decimal_places=2, default=0)

    request_qty      = models.DecimalField("발주요청 수량", max_digits=15, decimal_places=2)
    reason           = models.TextField("요청사유", blank=True)

    requested_by     = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='purchase_order_requests', verbose_name="요청자")
    requested_at     = models.DateTimeField("요청일시", auto_now_add=True)

    updated_by       = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='purchase_requests_updated', verbose_name="처리자")
    updated_at       = models.DateTimeField("최종수정", auto_now=True)
    note             = models.TextField("비고", blank=True)

    class Meta:
        verbose_name = "발주요청"
        verbose_name_plural = "발주요청"
        ordering = ['-requested_at']

    def __str__(self):
        return f"{self.request_no} [{self.get_status_display()}] {self.part_no}"

    @classmethod
    def generate_request_no(cls):
        from django.utils import timezone
        today = timezone.now().strftime('%Y%m%d')
        prefix = f"POR-{today}-"
        last = cls.objects.filter(request_no__startswith=prefix).order_by('-request_no').first()
        seq = int(last.request_no.split('-')[-1]) + 1 if last else 1
        return f"{prefix}{seq:04d}"


# -----------------------------------------------------------------------------
# LOT 관리품목 (Production Lot Managed Items)
# -----------------------------------------------------------------------------
class ProductionLotItem(models.Model):
    """
    [WMS] ERP 생산입고(lotNb)를 배치 단위로 추적할 품목.
    여기 등록된 품목만 MaterialStock/MaterialTransaction의 production_lot이
    채워지고, 같은 입고일자 안에서도 실제 생산 배치 단위로 FIFO가 세분화된다.
    미등록 품목은 지금처럼 입고일자(lot_no) 단위로만 관리됨 (동작 변화 없음).
    """
    part = models.OneToOneField(Part, on_delete=models.CASCADE, verbose_name="품목",
                                 related_name='production_lot_item')
    is_active = models.BooleanField("사용", default=True)
    remark = models.CharField("비고", max_length=200, blank=True)

    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, verbose_name="등록자")
    created_at = models.DateTimeField("등록일시", auto_now_add=True)

    class Meta:
        verbose_name = "LOT 관리품목"
        verbose_name_plural = "LOT 관리품목"
        ordering = ['part__part_no']

    def __str__(self):
        return f"{self.part.part_no} ({'사용' if self.is_active else '미사용'})"


class ResinType(models.Model):
    """원재료(수지) 품번별 재질. 성형 원단위 중량 관리의 재질별 집계 기준."""
    material_part_no = models.CharField("재료품번", max_length=50, unique=True)
    resin_type = models.CharField("재질", max_length=30)

    class Meta:
        verbose_name = "수지 재질"
        verbose_name_plural = "17. 수지 재질"
        ordering = ['material_part_no']

    def __str__(self):
        return f"{self.material_part_no} ({self.resin_type})"


# -----------------------------------------------------------------------------
# 시세·환율 (생산기획팀)
# -----------------------------------------------------------------------------
class MarketPrice(models.Model):
    """환율·금속 시세의 날짜별 값. 화면은 여기 저장된 값만 읽는다 (수집·입력은 material/market_price.py)."""
    ITEM_CHOICES = [
        ('USD', '미국 달러'), ('EUR', '유로'), ('CNY', '중국 위안'), ('JPY', '일본 엔(100엔)'),
        ('GOLD', '금'), ('SILVER', '은'), ('COPPER', '동'),
    ]
    SOURCE_CHOICES = [('BOK', '한국은행'), ('KNFA', '한국비철금속협회'), ('KGX', '한국금거래소'), ('MANUAL', '직접 입력')]

    item = models.CharField("항목", max_length=10, choices=ITEM_CHOICES)
    price_date = models.DateField("기준일")
    # 환율: 원(엔은 100엔당) / 금·은: 국제가 USD/T.oz / 동: LME 현물 USD/톤
    value = models.DecimalField("값", max_digits=16, decimal_places=4)
    value_krw = models.DecimalField("국내기준가(원/g)", max_digits=16, decimal_places=4, null=True, blank=True)  # 금·은만
    source = models.CharField("출처", max_length=10, choices=SOURCE_CHOICES)
    updated_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, verbose_name="입력자")
    updated_at = models.DateTimeField("저장일시", auto_now=True)

    class Meta:
        verbose_name = "시세·환율"
        verbose_name_plural = "18. 시세·환율"
        ordering = ['-price_date', 'item']
        constraints = [models.UniqueConstraint(fields=['item', 'price_date'], name='uniq_market_price_item_date')]

    def __str__(self):
        return f"{self.price_date} {self.get_item_display()} {self.value}"


class MarketPriceSource(models.Model):
    """자동 수집 출처별 마지막 결과 (출처마다 1행). 화면의 수집 상태 표시에 쓴다."""
    source = models.CharField("출처", max_length=10, unique=True)
    ok = models.BooleanField("성공", default=False)
    message = models.CharField("결과", max_length=200, blank=True)
    checked_at = models.DateTimeField("마지막 시도")
    succeeded_at = models.DateTimeField("마지막 성공", null=True, blank=True)

    class Meta:
        verbose_name = "시세 수집 상태"
        verbose_name_plural = "시세 수집 상태"

    def __str__(self):
        return f"{self.source} ({'성공' if self.ok else '실패'})"


# ---------------------------------------------------------------------------
# 고객 출하 관리 — 고객(경신) 포털 납품 내역을 올려 두고 출하 정보·현황을 계산한다.
# 조회·계산 전용 자료라 재고(MaterialStock/MaterialTransaction)와 이어지지 않는다.
# ---------------------------------------------------------------------------
# 고객 출하 도착처. 출하리스트에서 수량 칸 색으로 구분한다 (송도공장 녹색, 베트남 주황색, 사외창고 색 없음)
SHIP_DESTINATIONS = [('out', '사외창고'), ('songdo', '송도공장'), ('vietnam', '베트남')]


class CustomerShipItem(models.Model):
    """출하 품목 기준정보: 고객 품번 ↔ 진영 품번, 포장 사양, 설변일."""
    customer = models.CharField("고객사", max_length=30, default='경신')
    customer_part_no = models.CharField("고객 품번", max_length=50)
    part_no = models.CharField("진영 품번", max_length=50)  # 포털의 '업체품번'. 납품 내역과 이 값으로 잇는다
    part_name = models.CharField("품명", max_length=200, blank=True)
    group = models.CharField("구분", max_length=50, blank=True)
    box_qty = models.PositiveIntegerField("박스 포장수량", default=0)
    pack_qty = models.PositiveIntegerField("소포장 수량", default=0)
    max_stack = models.PositiveIntegerField("최대 적재 단수", default=0)
    box_type = models.CharField("박스 종류", max_length=30, blank=True)
    mass_production = models.CharField("양산 일정", max_length=30, blank=True)
    design_change_date = models.DateField("설변일", null=True, blank=True)
    destination = models.CharField("기본 도착처", max_length=10, choices=SHIP_DESTINATIONS, default='out')
    sort_order = models.PositiveIntegerField("표시 순서", default=0)
    updated_at = models.DateTimeField("수정일시", auto_now=True)
    updated_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, verbose_name="수정자")

    class Meta:
        verbose_name = "고객 출하 품목"
        verbose_name_plural = "고객 출하 품목"
        ordering = ['sort_order', 'id']
        constraints = [models.UniqueConstraint(fields=['customer', 'part_no'], name='uniq_customer_ship_item')]

    def __str__(self):
        return f"{self.customer} {self.customer_part_no}"


class CustomerShipUpload(models.Model):
    """납품 내역을 올린 기록 (누가·언제·몇 줄)."""
    customer = models.CharField("고객사", max_length=30, default='경신')
    file_name = models.CharField("파일 이름", max_length=200)
    uploaded_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, verbose_name="올린 사람")
    uploaded_at = models.DateTimeField("올린 일시", default=timezone.now)
    total_rows = models.PositiveIntegerField("파일의 줄 수", default=0)
    new_rows = models.PositiveIntegerField("새로 넣은 줄", default=0)
    duplicate_rows = models.PositiveIntegerField("중복이라 뺀 줄", default=0)
    first_invoice_date = models.DateField("가장 이른 송장일", null=True, blank=True)
    last_invoice_date = models.DateField("가장 늦은 송장일", null=True, blank=True)

    class Meta:
        verbose_name = "고객 출하 올린 기록"
        verbose_name_plural = "고객 출하 올린 기록"
        ordering = ['-uploaded_at', '-id']

    def __str__(self):
        return f"{self.customer} {self.file_name} ({self.new_rows}줄)"


class CustomerShipRecord(models.Model):
    """고객 포털 납품 내역 한 줄. row_key가 같으면 같은 줄로 보고 한 번만 둔다."""
    upload = models.ForeignKey(CustomerShipUpload, on_delete=models.CASCADE, related_name='records',
                               verbose_name="올린 기록")
    customer = models.CharField("고객사", max_length=30, default='경신')
    row_key = models.CharField("줄 식별값", max_length=40, unique=True)
    order_no = models.CharField("수주번호", max_length=30, blank=True)
    order_line = models.CharField("수주항번", max_length=10, blank=True)
    customer_part_no = models.CharField("고객 품번", max_length=50, blank=True)
    part_no = models.CharField("진영 품번", max_length=50, db_index=True)
    part_name = models.CharField("품명", max_length=200, blank=True)
    inspection = models.CharField("검사방법", max_length=20, blank=True)
    quantity = models.BigIntegerField("납품수량")
    lot_no = models.CharField("제조 LOT", max_length=20, blank=True)
    lot_date = models.DateField("LOT 날짜", null=True, blank=True)
    box_qty = models.IntegerField("BOX 수량", null=True, blank=True)
    pack_qty = models.IntegerField("봉지수량", null=True, blank=True)
    remark = models.CharField("비고", max_length=200, blank=True)
    order_remark = models.CharField("전체비고", max_length=200, blank=True)
    arrival_date = models.DateField("입하일자", null=True, blank=True)
    invoice_no = models.CharField("송장번호", max_length=30, db_index=True)
    delivery_seq = models.CharField("송장 순번", max_length=10, blank=True)
    invoice_date = models.DateField("송장일자", db_index=True)
    destination = models.CharField("납품처", max_length=100, blank=True)

    class Meta:
        verbose_name = "고객 출하 납품 내역"
        verbose_name_plural = "고객 출하 납품 내역"
        ordering = ['invoice_date', 'invoice_no', 'delivery_seq', 'id']
        indexes = [models.Index(fields=['part_no', 'lot_date'], name='cship_part_lot_idx')]

    def __str__(self):
        return f"{self.invoice_no}-{self.delivery_seq} {self.part_no} {self.quantity}"


class CustomerShipListRow(models.Model):
    """출하리스트 한 줄: 그날 출하할 품번·LOT·수량. 검증·시리얼·초물 여부는 저장하지 않고 볼 때마다 계산한다."""
    customer = models.CharField("고객사", max_length=30, default='경신')
    ship_date = models.DateField("출하일")
    part_no = models.CharField("진영 품번", max_length=50)
    lot_date = models.DateField("제조 LOT")
    quantity = models.BigIntegerField("수량")
    destination = models.CharField("도착처", max_length=10, choices=SHIP_DESTINATIONS, default='out')
    # 그날 리스트 안에서의 자리. 넣은 순서대로지만 같은 품번은 붙어 있고 그 안에서는 LOT 순이다.
    position = models.PositiveIntegerField("표시 순서", default=0)
    created_at = models.DateTimeField("추가 일시", default=timezone.now)
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, verbose_name="추가한 사람")

    class Meta:
        verbose_name = "고객 출하리스트 줄"
        verbose_name_plural = "고객 출하리스트 줄"
        ordering = ['ship_date', 'position', 'id']
        indexes = [models.Index(fields=['customer', 'ship_date'], name='cship_list_date_idx')]

    def __str__(self):
        return f"{self.ship_date} {self.part_no} {self.lot_date:%Y%m%d} {self.quantity}"


class CustomerShipLabel(models.Model):
    """발행한 박스 라벨 한 장 (엑셀 라벨 프로그램의 '발행내역'). 같은 품번·LOT·시리얼은 한 번만 발행된다.

    웹에서 인쇄하면 자동으로 쌓이고, 엑셀로 찍던 때의 내역은 파일을 올려 넣는다.
    발행을 취소하면(voided_at) 기록은 남기되 그 번호는 다시 쓸 수 있다: 겹치면 안 되는 것은 취소하지 않은 라벨끼리다.
    """
    SOURCES = [('excel', '엑셀'), ('web', '웹')]
    customer = models.CharField("고객사", max_length=30, default='경신')
    part_no = models.CharField("진영 품번", max_length=50)
    lot_date = models.DateField("제조 LOT")
    serial = models.PositiveIntegerField("시리얼")
    quantity = models.BigIntegerField("라벨 수량", default=0)
    ship_date = models.DateField("출하일")                           # 엑셀 내역은 발행일 (거의 모두 출하 당일에 찍었다)
    source = models.CharField("발행한 곳", max_length=10, choices=SOURCES, default='web')
    list_row = models.ForeignKey(CustomerShipListRow, on_delete=models.SET_NULL, null=True, blank=True,
                                 related_name='labels', verbose_name="출하리스트 줄")
    issued_at = models.DateTimeField("발행 일시", default=timezone.now)
    issued_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, verbose_name="발행한 사람")
    reprint_count = models.PositiveIntegerField("재발행 횟수", default=0)
    last_printed_at = models.DateTimeField("마지막 인쇄 일시", null=True, blank=True)
    voided_at = models.DateTimeField("발행 취소 일시", null=True, blank=True)
    voided_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
                                  verbose_name="발행을 취소한 사람")

    class Meta:
        verbose_name = "고객 출하 라벨 발행내역"
        verbose_name_plural = "고객 출하 라벨 발행내역"
        ordering = ['part_no', 'lot_date', 'serial']
        constraints = [models.UniqueConstraint(fields=['customer', 'part_no', 'lot_date', 'serial'],
                                               condition=models.Q(voided_at__isnull=True),
                                               name='uniq_customer_ship_label_live')]
        indexes = [models.Index(fields=['customer', 'ship_date'], name='cship_label_date_idx')]

    def __str__(self):
        return f"{self.part_no} {self.lot_date:%Y%m%d} {self.serial:04d}"


class CustomerShipPendingUpload(models.Model):
    """올렸지만 출하리스트와 달라서 아직 납품 내역에 넣지 않은 파일. 사용자가 넣거나 버리면 지운다."""
    customer = models.CharField("고객사", max_length=30, default='경신')
    file_name = models.CharField("파일 이름", max_length=200)
    uploaded_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, verbose_name="올린 사람")
    uploaded_at = models.DateTimeField("올린 일시", default=timezone.now)
    total_rows = models.PositiveIntegerField("파일의 줄 수", default=0)
    first_invoice_date = models.DateField("가장 이른 송장일", null=True, blank=True)
    last_invoice_date = models.DateField("가장 늦은 송장일", null=True, blank=True)
    rows = models.JSONField("넣을 줄", default=list)                 # 이미 들어 있는 줄을 뺀 새 줄 (날짜는 글자로 둔다)
    items = models.JSONField("함께 등록할 품목", default=list)        # MASTER 파일에서 읽은 품목 기준정보

    class Meta:
        verbose_name = "고객 출하 확인 대기 파일"
        verbose_name_plural = "고객 출하 확인 대기 파일"
        ordering = ['-uploaded_at', '-id']

    def __str__(self):
        return f"{self.customer} {self.file_name} (확인 대기 {len(self.rows)}줄)"


class CustomerOverseasOrder(models.Model):
    """고객(경신) 포털의 해외 수주 한 줄. 납품 내역(CustomerShipRecord)과 수주번호·수주항번·품번으로 이어
    얼마나 출하했는지 계산한다 (엑셀의 해외출하·해외출하현황 시트). 단가는 저장하지 않는다."""
    customer = models.CharField("고객사", max_length=30, default='경신')
    order_no = models.CharField("수주번호", max_length=30)
    order_line = models.CharField("수주항번", max_length=10)
    customer_part_no = models.CharField("고객 품번", max_length=50)
    part_no = models.CharField("진영 품번", max_length=50, blank=True)
    part_name = models.CharField("품명", max_length=200, blank=True)
    order_qty = models.BigIntegerField("수주량")
    due_date = models.DateField("입고요청일")
    order_remark = models.CharField("전체비고", max_length=200, blank=True)
    item_remark = models.CharField("품목비고", max_length=200, blank=True)
    box_qty = models.IntegerField("BOX 수량", null=True, blank=True)
    pack_qty = models.IntegerField("봉지수량", null=True, blank=True)
    supplier = models.CharField("공급업체", max_length=100, blank=True)
    updated_at = models.DateTimeField("등록·수정 일시", auto_now=True)
    updated_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, verbose_name="등록한 사람")

    class Meta:
        verbose_name = "고객 해외 수주"
        verbose_name_plural = "고객 해외 수주"
        ordering = ['due_date', 'order_no', 'order_line', 'id']
        constraints = [
            models.UniqueConstraint(fields=['customer', 'order_no', 'order_line', 'customer_part_no'],
                                    name='uniq_customer_overseas_order'),
        ]

    def __str__(self):
        return f"{self.customer} {self.order_no}-{self.order_line} {self.customer_part_no}"


class CustomerBacklogUpload(models.Model):
    """고객(경신) 포털의 발주 미납 현황을 올린 기록. 올릴 때마다 앞의 것을 지우므로 고객마다 한 건만 남는다."""
    customer = models.CharField("고객사", max_length=30, default='경신')
    file_name = models.CharField("파일 이름", max_length=200)
    uploaded_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, verbose_name="올린 사람")
    uploaded_at = models.DateTimeField("올린 일시", default=timezone.now)
    row_count = models.PositiveIntegerField("줄 수", default=0)

    class Meta:
        verbose_name = "고객 발주 미납 올린 기록"
        verbose_name_plural = "고객 발주 미납 올린 기록"
        ordering = ['-uploaded_at', '-id']

    def __str__(self):
        return f"{self.customer} {self.file_name} ({self.row_count}줄)"


class CustomerBacklogRow(models.Model):
    """발주 미납 현황 한 줄 (수주 한 건의 남은 수량). 품목별 발주 잔량은 볼 때마다 더해서 계산한다. 단가는 저장하지 않는다."""
    upload = models.ForeignKey(CustomerBacklogUpload, on_delete=models.CASCADE, related_name='rows',
                               verbose_name="올린 기록")
    order_no = models.CharField("수주번호", max_length=30)
    order_line = models.CharField("수주항번", max_length=10, blank=True)
    customer_part_no = models.CharField("고객 품번", max_length=50)
    part_no = models.CharField("진영 품번", max_length=50)
    part_name = models.CharField("품명", max_length=200, blank=True)
    order_qty = models.BigIntegerField("수주량", default=0)
    open_qty = models.BigIntegerField("미납량")
    due_date = models.DateField("입고요청일")
    order_remark = models.CharField("전체비고", max_length=200, blank=True)

    class Meta:
        verbose_name = "고객 발주 미납 줄"
        verbose_name_plural = "고객 발주 미납 줄"
        ordering = ['due_date', 'order_no', 'order_line', 'id']

    def __str__(self):
        return f"{self.order_no}-{self.order_line} {self.part_no} {self.open_qty}"


class CustomerShipPlanRow(models.Model):
    """출하 계획 한 줄: 그날 그 품목을 몇 박스, 어느 파렛트에 실어 어디로 보낼지. LOT은 아직 모른다.
    한 품목을 여러 파렛트·도착처로 나눠 보낼 수 있어서, 같은 날 같은 품목의 줄이 여러 개일 수 있다.
    전개용 출하리스트(현장에 주는 표)를 여기서 만든다. 출하리스트(CustomerShipListRow)와는 따로다."""
    customer = models.CharField("고객사", max_length=30, default='경신')
    ship_date = models.DateField("출하일")
    part_no = models.CharField("진영 품번", max_length=50)
    boxes = models.PositiveIntegerField("박스 수")
    pallet_no = models.PositiveSmallIntegerField("파렛트 번호", null=True, blank=True)
    destination = models.CharField("도착처", max_length=10, choices=SHIP_DESTINATIONS, default='out')
    updated_at = models.DateTimeField("수정일시", auto_now=True)
    updated_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, verbose_name="수정자")

    class Meta:
        verbose_name = "고객 출하 계획 줄"
        verbose_name_plural = "고객 출하 계획 줄"
        ordering = ['ship_date', 'id']
        indexes = [models.Index(fields=['customer', 'ship_date'], name='cship_plan_date_idx')]

    def __str__(self):
        return f"{self.ship_date} {self.part_no} {self.boxes}박스"


class CustomerShipListClose(models.Model):
    """출하 마감: 이 기록이 있는 출하일의 출하리스트는 줄을 넣거나 뺄 수 없다. 마감을 해제하면 지운다."""
    customer = models.CharField("고객사", max_length=30, default='경신')
    ship_date = models.DateField("출하일")
    closed_at = models.DateTimeField("마감 일시", default=timezone.now)
    closed_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, verbose_name="마감한 사람")

    class Meta:
        verbose_name = "고객 출하 마감"
        verbose_name_plural = "고객 출하 마감"
        constraints = [models.UniqueConstraint(fields=['customer', 'ship_date'], name='uniq_customer_ship_close')]

    def __str__(self):
        return f"{self.customer} {self.ship_date} 마감"


class CustomerShipListEvent(models.Model):
    """출하리스트 기록: 마감, 마감 해제(사유), 해제 실패, 줄을 뺀 일."""
    ACTIONS = [('close', '출하 마감'), ('reopen', '마감 해제'), ('denied', '해제 실패'), ('remove', '줄 빼기'),
               ('label_void', '라벨 발행 취소')]
    customer = models.CharField("고객사", max_length=30, default='경신')
    ship_date = models.DateField("출하일")
    action = models.CharField("한 일", max_length=10, choices=ACTIONS)
    detail = models.CharField("내용", max_length=300, blank=True)
    reason = models.CharField("사유", max_length=200, blank=True)
    user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, verbose_name="한 사람")
    created_at = models.DateTimeField("일시", default=timezone.now)

    class Meta:
        verbose_name = "고객 출하리스트 기록"
        verbose_name_plural = "고객 출하리스트 기록"
        ordering = ['-created_at', '-id']

    def __str__(self):
        return f"{self.ship_date} {self.get_action_display()} {self.detail}"


class Meeting(models.Model):
    """[업무포털] 회의: 소집(주제·안건을 먼저 배포) → 사전 의견 → 회의록 작성 → 인쇄."""
    STATUS_CHOICES = [('PLANNED', '소집'), ('DONE', '회의록 완료'), ('CLOSED', '종결')]
    KIND_CHOICES = [('', '일반 회의'), ('PNL', '경영점검회의')]

    title = models.CharField("회의 제목", max_length=120)
    kind = models.CharField("양식", max_length=10, blank=True, choices=KIND_CHOICES)
    section = models.CharField("부문", max_length=60, blank=True)                # 부문별 회의로 소집했을 때의 부문 (material/meeting_presets.py)
    site = models.CharField("거점", max_length=40, blank=True)
    organizer = models.CharField("소집부서", max_length=60, blank=True)
    pnl_period = models.CharField("손익 대상 기간", max_length=7, blank=True)       # 'YYYY-MM'
    pnl = models.JSONField("손익 참고자료", default=dict, blank=True)               # {항목: [예상실적, 확정실적]} 원 단위. material/meeting_format.py
    previous = models.ForeignKey('self', on_delete=models.SET_NULL, null=True, blank=True, related_name='next_meetings', verbose_name="이전 회의")
    # 회의록은 한 번에 한 사람만 쓴다: 지금 쓰는 사람과 마지막으로 고친 시각, 고칠 때마다 올라가는 번호. material/meeting_live.py
    body_writer = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+', verbose_name="회의록 쓰는 사람")
    body_writer_at = models.DateTimeField("회의록 쓰는 중", null=True, blank=True)
    body_writer_key = models.CharField("회의록 쓰는 사람 표", max_length=48, blank=True)     # 직원은 'u번호', 비회원은 'g'+접속 표
    body_writer_name = models.CharField("회의록 쓰는 사람 이름", max_length=60, blank=True)
    body_rev = models.PositiveIntegerField("회의록 번호", default=0)
    meeting_at = models.DateTimeField("회의 일시", null=True, blank=True)
    place = models.CharField("장소", max_length=80, blank=True)
    agenda = models.TextField("안건", blank=True)
    body = models.TextField("회의 내용", blank=True)            # 편집기로 쓴 글. 저장할 때 허용된 서식만 남긴다
    status = models.CharField("상태", max_length=10, choices=STATUS_CHOICES, default='PLANNED')
    author = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='meetings_written', verbose_name="작성자")
    attendees = models.ManyToManyField(User, blank=True, related_name='meetings_invited', verbose_name="참석자")
    other_attendees = models.CharField("그 외 참석자", max_length=1000, blank=True)   # 외부 참석자 명단을 글로 모은 것 (메일·인쇄용)
    extra_emails = models.TextField("추가 메일 주소", blank=True)       # 직원 목록에 없는 받는 사람. 쉼표로 구분
    invited_at = models.DateTimeField("소집 메일 발송", null=True, blank=True)
    guest_key = models.CharField("비회원 링크 열쇠", max_length=64, null=True, blank=True, unique=True)   # 이 열쇠가 든 주소로는 로그인 없이 이 회의만 본다
    created_at = models.DateTimeField("작성", auto_now_add=True)
    updated_at = models.DateTimeField("수정", auto_now=True)

    class Meta:
        verbose_name = "회의"
        verbose_name_plural = "회의"
        ordering = ['-meeting_at', '-id']

    def __str__(self):
        return self.title


class MeetingComment(models.Model):
    """회의 전후에 다는 의견."""
    meeting = models.ForeignKey(Meeting, on_delete=models.CASCADE, related_name='comments')
    author = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, verbose_name="작성자")
    text = models.TextField("의견")
    guest_name = models.CharField("비회원 이름", max_length=40, blank=True)   # 비회원 링크로 남긴 의견이면 적은 이름 (author는 비어 있다)
    created_at = models.DateTimeField("작성", auto_now_add=True)

    class Meta:
        verbose_name = "회의 의견"
        verbose_name_plural = "회의 의견"
        ordering = ['created_at', 'id']


class MeetingImage(models.Model):
    """회의 내용에 넣은 그림. 로그인한 내부 직원에게만 보여 주려고 화면 함수를 거쳐 내보낸다."""
    meeting = models.ForeignKey(Meeting, on_delete=models.CASCADE, null=True, blank=True, related_name='images')
    file = models.FileField("그림", upload_to='meetings/%Y/%m/')
    uploaded_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "회의 그림"
        verbose_name_plural = "회의 그림"


class MeetingFile(models.Model):
    """회의 첨부 파일. 권한을 확인한 뒤에만 내려받게 하려고 media 밖(PRIVATE_FILE_ROOT)에 둔다."""
    meeting = models.ForeignKey(Meeting, on_delete=models.CASCADE, related_name='files')
    file = models.FileField("파일", upload_to='meetings/%Y/%m/', storage=PrivateStorage(), max_length=200)
    name = models.CharField("파일 이름", max_length=200)
    size = models.PositiveBigIntegerField("크기", default=0)
    uploaded_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "회의 첨부"
        verbose_name_plural = "회의 첨부"
        ordering = ['id']


class MeetingTopic(models.Model):
    """회의 안건 한 건과 그 추진 현황. 안건은 작성자가 올리고, 추진 현황은 참석자가 보기 화면에서 적는다."""
    STATUS_CHOICES = [('', '미작성'), ('DOING', '진행'), ('DONE', '완료'), ('LATE', '지연')]
    SOURCE_CHOICES = [('', ''), ('CARRY', '이월'), ('MUST', '필수 보고')]

    meeting = models.ForeignKey(Meeting, on_delete=models.CASCADE, related_name='topics')
    order = models.PositiveIntegerField("순서", default=0)
    title = models.CharField("안건", max_length=200)
    dept = models.CharField("실행부서", max_length=60, blank=True)
    plan = models.TextField("추진 계획", blank=True)
    progress = models.TextField("진척 현황", blank=True)
    status = models.CharField("진행 상태", max_length=10, blank=True, choices=STATUS_CHOICES)
    source = models.CharField("어디서 왔나", max_length=10, blank=True, choices=SOURCE_CHOICES)   # 이전 회의에서 넘어온 안건
    # 이월 안건: 지난 회의 후속업무 한 줄마다 이번 결과와 상태. [{text, due, owner, result, state}] material/meeting_format.py
    checks = models.JSONField("지난 회의 할 일 결과", default=list, blank=True)
    reported_by = models.CharField("적은 사람", max_length=60, blank=True)
    reported_at = models.DateTimeField("적은 시각", null=True, blank=True)

    class Meta:
        ordering = ['order', 'id']
        verbose_name = "회의 안건"
        verbose_name_plural = "회의 안건"


class MeetingTopicStep(models.Model):
    """안건의 후속업무 한 줄: 할 일, 목표 일정, 담당자. 안건 하나에 여러 줄을 적는다."""
    topic = models.ForeignKey(MeetingTopic, on_delete=models.CASCADE, related_name='steps')
    order = models.PositiveIntegerField("순서", default=0)
    text = models.TextField("후속업무 진행 계획", blank=True)
    due_date = models.DateField("목표 일정", null=True, blank=True)
    owner = models.CharField("담당자", max_length=60, blank=True)

    class Meta:
        ordering = ['order', 'id']
        verbose_name = "회의 안건 후속업무"
        verbose_name_plural = "회의 안건 후속업무"


class MeetingFollowup(models.Model):
    """다음 회의에서 꼭 보고받을 안건. [다음 회의 소집]을 누르면 새 회의의 안건으로 들어간다."""
    meeting = models.ForeignKey(Meeting, on_delete=models.CASCADE, related_name='followups')
    order = models.PositiveIntegerField("순서", default=0)
    title = models.CharField("안건", max_length=200)
    dept = models.CharField("실행부서", max_length=60, blank=True)

    class Meta:
        ordering = ['order', 'id']
        verbose_name = "다음 회의 보고 안건"
        verbose_name_plural = "다음 회의 보고 안건"


class MeetingTopicPreset(models.Model):
    """회의 설정: 부문과 그 부문의 고정 안건 한 건. 관리자가 화면에서 고친다 (material/meeting_presets.py)."""
    group = models.CharField("부문", max_length=60)
    title = models.CharField("안건", max_length=200)
    position = models.PositiveIntegerField("순서", default=0)

    class Meta:
        ordering = ['position', 'id']
        verbose_name = "회의 고정 안건"
        verbose_name_plural = "회의 고정 안건"


class MeetingGuest(models.Model):
    """회의에 오는 외부 참석자 한 명."""
    meeting = models.ForeignKey(Meeting, on_delete=models.CASCADE, related_name='guests')
    order = models.PositiveIntegerField("순서", default=0)
    company = models.CharField("소속", max_length=60, blank=True)
    name = models.CharField("이름", max_length=40, blank=True)
    title = models.CharField("직책", max_length=40, blank=True)

    class Meta:
        ordering = ['order', 'id']
        verbose_name = "회의 외부 참석자"
        verbose_name_plural = "회의 외부 참석자"


class ErpPurchaseOrder(models.Model):
    """ERP 발주서 한 장 (받아 둔 것). 상세를 다시 물을지 가리려고 모든 발주서를 기억한다. material/erp_purchase_orders.py"""
    po_no = models.CharField("발주번호", max_length=20, unique=True)
    po_date = models.DateField("발주일", db_index=True)
    vendor_code = models.CharField("거래처코드", max_length=20, blank=True)
    erp_modified = models.CharField("ERP 수정 시각", max_length=30, blank=True)
    checked_at = models.DateTimeField("상세 조회 시각", null=True, blank=True)
    listed_at = models.DateTimeField("ERP와 맞춘 시각", null=True, blank=True)

    class Meta:
        verbose_name = "ERP 발주서"
        verbose_name_plural = "ERP 발주서"


class ErpPurchaseOrderLine(models.Model):
    """ERP 발주서의 원재료 줄. 단가·금액은 저장하지 않는다."""
    order = models.ForeignKey(ErpPurchaseOrder, on_delete=models.CASCADE, related_name='lines')
    seq = models.PositiveIntegerField("발주순번")
    part_no = models.CharField("품번", max_length=50, db_index=True)
    quantity = models.FloatField("발주수량")
    received = models.FloatField("입고수량", default=0)
    due_date = models.DateField("납기일", null=True, blank=True)
    valid = models.BooleanField("유효", default=True)
    open = models.BooleanField("덜 들어옴", default=False, db_index=True)

    class Meta:
        verbose_name = "ERP 발주 줄"
        verbose_name_plural = "ERP 발주 줄"
        constraints = [models.UniqueConstraint(fields=['order', 'seq'], name='erp_po_line_once')]


class ErpPurchaseOrderRequest(models.Model):
    """원재료 발주 화면에서 ERP로 보낸 발주 등록 요청. 누가 무엇을 보냈는지 남기고 같은 요청이 두 번 가는 것을 막는다. 단가는 남기지 않는다."""
    SENDING, DONE, FAILED, UNKNOWN = 'sending', 'done', 'failed', 'unknown'
    STATUS_CHOICES = [(SENDING, '보내는 중'), (DONE, '등록됨'), (FAILED, '실패'), (UNKNOWN, '확인 필요')]

    token = models.CharField("요청 표", max_length=80, unique=True)
    user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, verbose_name="등록한 사람")
    created_at = models.DateTimeField("보낸 시각", auto_now_add=True)
    vendor_code = models.CharField("ERP 거래처코드", max_length=20)
    vendor_name = models.CharField("거래처", max_length=100, blank=True, default='')
    lines = models.JSONField("품목(품번·수량·납기)", default=list)
    status = models.CharField("결과", max_length=10, choices=STATUS_CHOICES, default=SENDING)
    po_no = models.CharField("발주번호", max_length=20, blank=True, default='')
    error = models.CharField("오류", max_length=300, blank=True, default='')

    class Meta:
        verbose_name = "ERP 발주 등록 요청"
        verbose_name_plural = "ERP 발주 등록 요청"
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.vendor_name or self.vendor_code} {self.po_no or self.get_status_display()}"


class ErpPurchaseOrderChange(models.Model):
    """원재료 발주 화면 「낸 발주」 탭에서 ERP 발주를 취소·수정한 기록. 단가는 남기지 않는다. material/erp_po_change.py"""
    CANCEL, REMOVE, CHANGE = 'cancel', 'remove', 'change'
    ACTION_CHOICES = [(CANCEL, '발주 취소'), (REMOVE, '줄 삭제'), (CHANGE, '수량·납기 수정')]
    SENDING, DONE, FAILED, HALF = 'sending', 'done', 'failed', 'half'
    STATUS_CHOICES = [(SENDING, '보내는 중'), (DONE, '완료'), (FAILED, '실패'), (HALF, '확인 필요')]

    token = models.CharField("요청 표", max_length=80, unique=True)
    user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, verbose_name="고친 사람")
    created_at = models.DateTimeField("보낸 시각", auto_now_add=True)
    action = models.CharField("할 일", max_length=10, choices=ACTION_CHOICES)
    po_no = models.CharField("발주번호", max_length=20)
    seq = models.PositiveIntegerField("발주순번", null=True, blank=True)
    part_no = models.CharField("품번", max_length=50, blank=True, default='')
    before = models.JSONField("고치기 전(수량·납기)", default=dict, blank=True)
    after = models.JSONField("고친 뒤(수량·납기)", default=dict, blank=True)
    status = models.CharField("결과", max_length=10, choices=STATUS_CHOICES, default=SENDING)
    error = models.CharField("오류", max_length=300, blank=True, default='')

    class Meta:
        verbose_name = "ERP 발주 취소·수정 기록"
        verbose_name_plural = "ERP 발주 취소·수정 기록"
        ordering = ['-created_at']


class BudgetLine(models.Model):
    """[업무포털 > 경영관리] 한 해 경비 예산의 한 줄(계정·세목·세부항목). 금액은 원 단위 정수."""
    year = models.PositiveIntegerField("연도", db_index=True)
    division = models.CharField("예산관리본부", max_length=50, blank=True, default='')
    team = models.CharField("예산관리팀", max_length=50, blank=True, default='', db_index=True)
    seq = models.PositiveIntegerField("엑셀 순서", default=0)
    excluded = models.BooleanField("예산관리 제외 항목", default=False)
    fund_code = models.CharField("자금코드", max_length=30, blank=True, default='')
    account_no = models.CharField("계정NO", max_length=20, blank=True, default='')
    account_name = models.CharField("계정명", max_length=60, blank=True, default='')
    item_no = models.CharField("세목NO", max_length=20, blank=True, default='')
    item_name = models.CharField("세목명", max_length=60, blank=True, default='')
    detail1 = models.CharField("세부항목-1", max_length=120, blank=True, default='')
    detail2 = models.CharField("세부항목-2", max_length=120, blank=True, default='')
    plan = models.JSONField("월별 기초 예산(1~12월)", default=list)
    saving_target = models.BigIntegerField("원가절감 목표금액", default=0)
    # 절감 목표를 잡은 방식: ''=금액, RATE=기초 예산의 비율, LUMP=일시납(기초 예산 − 일시납 금액)
    target_kind = models.CharField("절감 목표 방식", max_length=10, blank=True, default='')
    target_rate = models.DecimalField("절감 비율(%)", max_digits=5, decimal_places=2, default=0)
    lump_amount = models.BigIntegerField("일시납 금액", default=0)
    lump_month = models.PositiveSmallIntegerField("일시납 하는 달", default=0)
    # 경비 마감: 더 쓰지 않기로 굳힌 줄. 그때 남은 금액(기초 예산 − 집행액)이 절감 확정액이다.
    closed_at = models.DateTimeField("마감 시각", null=True, blank=True)
    closed_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+', verbose_name="마감한 사람")
    saved_amount = models.BigIntegerField("절감 확정액", default=0)

    class Meta:
        verbose_name = "예산 항목"
        verbose_name_plural = "예산 항목"
        ordering = ['year', 'team', 'seq', 'id']

    def __str__(self):
        return f"{self.year} {self.team} {self.item_name} {self.detail1}".strip()


class BudgetTeamLink(models.Model):
    """엑셀의 예산관리팀을 볼 수 있는 계정 부서와 사람. 이름이 같은 부서는 여기 없어도 본다."""
    team = models.CharField("예산관리팀", max_length=100, unique=True)
    departments = models.TextField("볼 수 있는 계정 부서(줄마다 하나)", blank=True, default='')
    users = models.ManyToManyField(User, blank=True, related_name='+', verbose_name="볼 수 있는 사람")

    class Meta:
        verbose_name = "예산 부서 연결"
        verbose_name_plural = "예산 부서 연결"
        ordering = ['team']

    def __str__(self):
        return self.team

    def department_list(self):
        return [name.strip() for name in self.departments.splitlines() if name.strip()]


class BudgetSpend(models.Model):
    """예산 항목에서 쓴 금액 한 건."""
    line = models.ForeignKey(BudgetLine, on_delete=models.CASCADE, related_name='spends', verbose_name="예산 항목")
    used_on = models.DateField("사용일", db_index=True)
    amount = models.BigIntegerField("금액")
    note = models.CharField("내용", max_length=200, blank=True, default='')
    user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, verbose_name="입력한 사람")
    created_at = models.DateTimeField("입력 시각", auto_now_add=True)

    class Meta:
        verbose_name = "예산 사용 내역"
        verbose_name_plural = "예산 사용 내역"
        ordering = ['-used_on', '-id']


class PortalNotice(models.Model):
    """[업무포털] 사내 공지사항. 협력사도 보는 SCM 공지(orders.Notice)와 따로 둔다. material/portal_notice.py"""
    title = models.CharField("제목", max_length=200)
    content = models.TextField("내용", blank=True)
    is_important = models.BooleanField("중요 공지", default=False)
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+', verbose_name="작성자")
    created_at = models.DateTimeField("작성", auto_now_add=True)
    updated_at = models.DateTimeField("수정", auto_now=True)

    class Meta:
        verbose_name = "업무포털 공지사항"
        verbose_name_plural = "업무포털 공지사항"
        ordering = ['-is_important', '-created_at']

    def __str__(self):
        return self.title
