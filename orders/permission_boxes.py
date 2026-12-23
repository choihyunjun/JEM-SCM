"""권한 화면의 체크 중 사용자 정보(UserProfile) 칸이 아닌 것.

재료 이동 요청 승인은 원래 [승인권한 관리] 목록(TransferRequestApprover)으로만 줄 수 있었다.
권한 화면의 「이동 요청 승인」 체크는 같은 목록을 넣고 뺀다. 두 화면이 늘 같은 내용을 보여 준다.
"""

TRANSFER_APPROVE = 'can_wms_transfer_approve'


def is_transfer_approver(user):
    from material.models import TransferRequestApprover
    return TransferRequestApprover.objects.filter(user=user).exists()


def set_transfer_approver(user, on, by, role):
    """체크를 켜면 승인권한자 목록에 넣고, 끄면 뺀다. 협력업체 계정은 넣지 않는다."""
    from material.models import TransferRequestApprover
    if on and role != 'VENDOR':
        TransferRequestApprover.objects.get_or_create(user=user, defaults={'added_by': by})
    else:
        TransferRequestApprover.objects.filter(user=user).delete()


def without_extra_boxes(fields_by_category):
    """역할별 기본 권한에는 승인 체크를 두지 않는다 (승인자는 사람마다 따로 정한다)."""
    return {
        category: [(name, label) for name, label in fields if name != TRANSFER_APPROVE]
        for category, fields in fields_by_category.items()
    }
