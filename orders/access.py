"""Explicit permissions and vendor ownership shared by views and templates."""
from django.core.exceptions import PermissionDenied

LEGACY_PERMISSIONS = {
    'can_view_orders': 'can_scm_order_view',
    'can_view_order': 'can_scm_order_view',
    'can_register_orders': 'can_scm_order_edit',
    'can_view_inventory': 'can_scm_inventory_view',
    'can_manage_incoming': 'can_scm_incoming_edit',
    'can_manage_parts': 'can_scm_admin',
    'can_view_reports': 'can_scm_report',
    'can_access_scm_admin': 'can_scm_admin',
}
PORTAL_PERMISSIONS = ('can_portal_common', 'can_portal_molding', 'can_portal_mold', 'can_portal_planning')
# 권한 화면에 보이는 WMS 메뉴 칸. 여러 화면이 같이 쓰는 조회 기능(품번 검색, 라벨 조회 등)은
# 이 중 하나만 있어도 열린다. 예전에는 화면에 없는 '재고 조회' 칸이 있어야 해서 막혔다.
WMS_SCREEN_PERMISSIONS = (
    'can_wms_stock_list', 'can_wms_stock_transfer', 'can_wms_transfer_history',
    'can_wms_transaction_history', 'can_wms_lot_allocation',
    'can_wms_incoming_process', 'can_wms_incoming_history', 'can_wms_incoming_label',
    'can_wms_outgoing_process', 'can_wms_outgoing_history', 'can_wms_outbound', 'can_wms_stock_return',
    'can_wms_bom_list', 'can_wms_bom_upload', 'can_wms_bom_calc',
    'can_wms_erp_sync', 'can_wms_storage_layout', 'can_wms_storage_rack',
    'can_wms_storage_setting', 'can_wms_storage_expiry', 'can_wms_transfer_request',
    'can_wms_purchase_approve',
)
LOOKUP_PERMISSIONS = ('can_wms_stock_view',) + PORTAL_PERMISSIONS + WMS_SCREEN_PERMISSIONS
VENDOR_BLOCKED = {
    'can_scm_order_edit', 'can_scm_incoming_edit', 'can_scm_admin', 'can_scm_report',
}


def has_permission(user, permission):
    if not user or not user.is_authenticated:
        return False
    if user.is_superuser:
        return True
    profile = getattr(user, 'profile', None)
    permission = LEGACY_PERMISSIONS.get(permission, permission)
    if not profile:
        return False
    if permission == 'can_scm_order_approve':
        restricted, vendor, _ = vendor_identity(user)
        if restricted:
            return bool(vendor and profile.can_scm_order_view)
        return has_permission(user, 'can_scm_order_edit')
    if profile.role == 'VENDOR' and permission in VENDOR_BLOCKED:
        return False
    return bool(getattr(profile, permission, False))


def vendor_identity(user):
    """Return (restricted, vendor, organization); missing links never mean internal."""
    from .models import Vendor, Organization
    if user.is_superuser:
        return False, None, None
    profile = getattr(user, 'profile', None)
    if not profile:
        return True, None, None
    org = profile.org
    direct = Vendor.objects.filter(user=user).first()
    restricted = profile.role == 'VENDOR' or bool(org and org.org_type == 'VENDOR') or bool(direct)
    if not restricted:
        return False, None, None
    # 소속 조직(UserProfile.org) 연결이 기준이다. 예전 Vendor.user 연결은 조직 연결이 없을 때만 쓴다.
    linked = org.linked_vendor if org and org.org_type == 'VENDOR' else None
    vendor = linked or direct
    if not org or org.org_type != 'VENDOR':
        org = Organization.objects.filter(linked_vendor=vendor).first() if vendor else None
    return True, vendor, org


def scope_vendor_queryset(user, qs, field='vendor', organization=False):
    restricted, vendor, org = vendor_identity(user)
    if not restricted:
        return qs
    owner = org if organization else vendor
    return qs.filter(**{field: owner}) if owner else qs.none()


def validate_vendor_assignment(user, vendor_id):
    restricted, vendor, org = vendor_identity(user)
    if restricted and (not org or str(vendor_id) != str(org.pk)):
        raise PermissionDenied('다른 협력사의 자료를 등록하거나 변경할 수 없습니다.')


def visible_delivery(user, delivery):
    """Every line must belong to the caller; mixed/unknown legacy owners fail closed."""
    from .models import Part
    restricted, vendor, _ = vendor_identity(user)
    if not restricted:
        return True
    if not vendor or not delivery.items.exists():
        return False
    owned = Part.objects.filter(vendor=vendor).values_list('part_no', flat=True)
    return not delivery.items.exclude(part_no__in=owned).exists()
