from django.urls import path
from . import views
from . import erp_recovery
from . import label_reissue, late_defect, molding_report, receipt_price
from . import erp_po_change, erp_po_register, market_price, resin_order, resin_yield
from . import bom_jobs
from . import customer_shipping
from . import order_backlog
from . import shipping_spread
from . import overseas_orders
from . import budget
from . import portal_notice
from . import budget_links
from . import meetings
from . import molding_parts
from . import meeting_files
from . import meeting_format
from . import meeting_live
from . import meeting_guest
from . import meeting_items
from . import meeting_presets
from . import shipping_close
from . import shipping_labels

app_name = 'material'

urlpatterns = [
    path('inbound/erp-operations/', erp_recovery.incoming_operations, name='erp_incoming_operations'),
    path('', views.dashboard, name='dashboard'),
    path('api/dashboard/', views.dashboard_api, name='dashboard_api'),

    # 고객 출하 관리 (고객 포털 납품 내역 기반, 재고는 바꾸지 않는다)
    path('customer-shipping/', customer_shipping.customer_shipping, name='customer_shipping'),
    path('customer-shipping/upload/', customer_shipping.customer_shipping_upload, name='customer_shipping_upload'),
    path('customer-shipping/upload/<int:upload_id>/cancel/', customer_shipping.customer_shipping_upload_cancel, name='customer_shipping_upload_cancel'),
    path('customer-shipping/pending/<int:pending_id>/confirm/', customer_shipping.customer_shipping_pending_confirm, name='customer_shipping_pending_confirm'),
    path('customer-shipping/pending/<int:pending_id>/discard/', customer_shipping.customer_shipping_pending_discard, name='customer_shipping_pending_discard'),
    path('customer-shipping/item/save/', customer_shipping.customer_shipping_item_save, name='customer_shipping_item_save'),
    path('customer-shipping/item/<int:item_id>/delete/', customer_shipping.customer_shipping_item_delete, name='customer_shipping_item_delete'),
    path('customer-shipping/list/add/', customer_shipping.customer_shipping_list_add, name='customer_shipping_list_add'),
    path('customer-shipping/list/<int:row_id>/delete/', customer_shipping.customer_shipping_list_delete, name='customer_shipping_list_delete'),
    path('customer-shipping/plan/save/', shipping_spread.customer_shipping_plan_save, name='customer_shipping_plan_save'),
    path('customer-shipping/list/close/', shipping_close.customer_shipping_list_close, name='customer_shipping_list_close'),
    path('customer-shipping/list/reopen/', shipping_close.customer_shipping_list_reopen, name='customer_shipping_list_reopen'),
    path('customer-shipping/excel/', customer_shipping.customer_shipping_excel, name='customer_shipping_excel'),
    path('customer-shipping/labels/', shipping_labels.customer_shipping_labels, name='customer_shipping_labels'),
    path('customer-shipping/labels/issue/', shipping_labels.customer_shipping_labels_issue, name='customer_shipping_labels_issue'),
    path('customer-shipping/labels/void/', shipping_labels.customer_shipping_labels_void, name='customer_shipping_labels_void'),
    path('customer-shipping/labels/history/', shipping_labels.customer_shipping_labels_history, name='customer_shipping_labels_history'),
    path('customer-shipping/labels/printer-setup/', shipping_labels.customer_shipping_labels_printer_setup, name='customer_shipping_labels_printer_setup'),
    path('customer-shipping/backlog/upload/', order_backlog.customer_backlog_upload, name='customer_backlog_upload'),
    path('customer-shipping/overseas/upload/', overseas_orders.customer_overseas_upload, name='customer_overseas_upload'),
    path('customer-shipping/overseas/<int:order_id>/delete/', overseas_orders.customer_overseas_delete, name='customer_overseas_delete'),
    
    # 1. 재고/수불 관리
    path('stock/', views.stock_list, name='stock_list'),
    path('stock/transfer/', views.stock_transfer, name='stock_transfer'),
    path('stock/transfer/history/', views.transfer_history, name='transfer_history'),
    path('transaction/history/', views.transaction_history, name='transaction_history'),
    path('transaction/history/excel/', views.transaction_history_excel, name='transaction_history_excel'),
    
    # 2. 입고 관리
    path('inbound/manual/', views.manual_incoming, name='manual_incoming'),
    path('inbound/manual/cancel/<int:trx_id>/', views.cancel_manual_incoming, name='cancel_manual_incoming'),
    path('inbound/manual/cancel-bulk/', views.bulk_cancel_manual_incoming, name='bulk_cancel_manual_incoming'),
    path('inbound/manual/edit/<int:trx_id>/', views.edit_manual_incoming, name='edit_manual_incoming'),
    path('inbound/erp-sync/', views.erp_incoming_sync, name='erp_incoming_sync'),
    path('api/check-open-orders/', views.api_check_open_orders, name='api_check_open_orders'),

    # [핵심] views.incoming_history 함수와 연결하고, name도 'incoming_history'로 설정
    path('inbound/history/', views.incoming_history, name='incoming_history'),
    path('inbound/defect/<int:trx_id>/', late_defect.late_defect, name='late_defect'),
    path('inbound/history/reregister/<int:trx_id>/', views.reregister_erp_price, name='reregister_erp_price'),
    path('inbound/history/price-preview/', receipt_price.price_preview, name='receipt_price_preview'),
    path('inbound/history/cancel/<int:trx_id>/', views.cancel_manual_incoming, name='cancel_incoming_history'),
    path('inbound/history/edit/<int:trx_id>/', views.edit_manual_incoming, name='edit_incoming_history'),

    # 3. 출고 관리
    path('outbound/manual/', views.manual_outgoing, name='manual_outgoing'),
    path('outbound/manual/cancel/<int:trx_id>/', views.cancel_manual_outgoing, name='cancel_manual_outgoing'),
    path('outbound/history/', views.outgoing_history, name='outgoing_history'),
    path('outbound/history/excel/', views.outgoing_history_excel, name='outgoing_history_excel'),

    # 4. 현장 지원
    path('tag/create/', views.process_tag_form, name='process_tag_form'),
    path('tag/print/', views.process_tag_print, name='process_tag_print'),

    # 현품표 스캔 API (중복 스캔 확인)
    path('api/tag/scan/', views.api_process_tag_scan, name='api_process_tag_scan'),
    path('api/tag/cancel-scan/', views.api_process_tag_cancel_scan, name='api_process_tag_cancel_scan'),
    path('api/label/<str:label_id>/', views.api_label_lookup, name='api_label_lookup'),
    path('api/tag/<str:tag_id>/', views.api_process_tag_info, name='api_process_tag_info'),
    path('api/scan-history/', views.api_scan_history_by_part, name='api_scan_history_by_part'),
    
    # [신규] 재고 조사 (QR 스캔)
    path('inventory-check/', views.inventory_check_list, name='inventory_check_list'),
    path('inventory-check/create/', views.inventory_check_create, name='inventory_check_create'),
    path('inventory-check/<int:pk>/scan/', views.inventory_check_scan, name='inventory_check_scan'),
    path('inventory-check/<int:pk>/scan/api/', views.inventory_check_scan_api, name='inventory_check_scan_api'),
    path('inventory-check/<int:pk>/complete/', views.inventory_check_complete, name='inventory_check_complete'),
    path('inventory-check/<int:pk>/result/', views.inventory_check_result, name='inventory_check_result'),

    # [신규] 재고 종합 조회 (피벗 테이블)
    path('inventory-summary/', views.inventory_summary, name='inventory_summary'),
    path('inventory-summary/excel/', views.inventory_summary_excel, name='inventory_summary_excel'),

    # [기존] 재고 조사 (수동)
    path('stock/check/', views.stock_check, name='stock_check'),
    path('stock/check/result/', views.stock_check_result, name='stock_check_result'),
    path('outbound/return/', views.stock_return, name='stock_return'),
    
    path('outbound/return/print/<int:trx_id>/', views.print_return_note, name='print_return_note'),
    path('stock/move/', views.stock_move, name='stock_move'),
    path('api/part-exists/', views.api_part_exists, name='api_part_exists'),

    # LOT 관리 API
    path('stock/lot-details/<str:part_no>/', views.get_lot_details, name='wms_lot_details'),
    path('api/available-lots/', views.api_get_available_lots, name='api_get_available_lots'),

    # LOT 배분
    path('stock/lot-allocation/', views.lot_allocation, name='lot_allocation'),
    path('stock/lot-allocation/print/', views.lot_allocation_print, name='lot_allocation_print'),
    path('stock/lot-allocation/rm-print/', views.lot_allocation_rm_print, name='lot_allocation_rm_print'),
    path('stock/lot-allocation/plt-print/', views.lot_allocation_plt_print, name='lot_allocation_plt_print'),
    path('api/null-stock-info/', views.api_null_stock_info, name='api_null_stock_info'),
    path('api/lot-change/', views.api_lot_change, name='api_lot_change'),

    # ERP 동기화
    path('erp-sync/', views.erp_sync, name='erp_sync'),
    path('erp-sync/export/', views.erp_sync_export, name='erp_sync_export'),
    path('erp-stock/', views.erp_stock_manage, name='erp_stock_manage'),
    path('erp-stock/init-progress/', views.erp_stock_init_progress, name='erp_stock_init_progress'),
    path('erp-sync/progress/', views.erp_sync_progress, name='erp_sync_progress'),
    path('erp-master-sync/', views.erp_master_sync, name='erp_master_sync'),

    # BOM 관리
    path('bom/', views.bom_list, name='bom_list'),
    path('bom/calculate/', views.bom_calculate, name='bom_calculate'),
    path('bom/calculate/jobs/', bom_jobs.start, name='bom_job_start'),
    path('bom/calculate/jobs/<uuid:job_id>/step/', bom_jobs.step, name='bom_job_step'),
    path('bom/calculate/template/', views.bom_calc_template, name='bom_calc_template'),
    path('bom/calculate/export/', views.bom_calc_export, name='bom_calc_export'),
    path('bom/calculate/batch-export/', views.bom_calc_batch_export, name='bom_calc_batch_export'),
    path('bom/calculate/demand-export/', views.bom_calc_demand_export, name='bom_calc_demand_export'),
    path('bom/calculate/group-export/', views.bom_group_export, name='bom_group_export'),
    path('bom/detail/<str:part_no>/', views.bom_detail, name='bom_detail'),
    path('api/bom/calculate/', views.api_bom_calculate, name='api_bom_calculate'),
    path('bom/register-demand/', views.bom_register_demand, name='bom_register_demand'),
    path('api/bom/sync-missing/', views.bom_sync_missing, name='bom_sync_missing'),
    path('bom/sync/', views.bom_sync, name='bom_sync'),
    path('bom/sync/<str:part_no>/', views.bom_sync_single, name='bom_sync_single'),

    # 원재료 관리
    path('raw-material/', views.raw_material_layout, name='raw_material_layout'),
    path('raw-material/incoming/', views.raw_material_incoming, name='raw_material_incoming'),
    path('raw-material/incoming/bulk-print-labels/', views.bulk_print_raw_material_labels, name='bulk_print_raw_material_labels'),
    path('raw-material/rack-manage/', views.raw_material_rack_manage, name='raw_material_rack_manage'),
    path('raw-material/setting/', views.raw_material_setting, name='raw_material_setting'),
    path('raw-material/setting/auto-stock/', views.api_raw_material_auto_stock, name='api_raw_material_auto_stock'),

    path('stock/production-lot-item/', views.production_lot_item_list, name='production_lot_item_list'),
    path('stock/production-lot-item/<int:item_id>/toggle/', views.production_lot_item_toggle, name='production_lot_item_toggle'),
    path('stock/production-lot-item/<int:item_id>/delete/', views.production_lot_item_delete, name='production_lot_item_delete'),
    path('raw-material/expiry/', views.raw_material_expiry, name='raw_material_expiry'),
    path('raw-material/expiry/display/', views.set_expiry_display, name='set_expiry_display'),
    path('raw-material/expiry/<int:trx_id>/edit/', views.edit_movement_expiry, name='edit_movement_expiry'),
    path('raw-material/expiry/<int:trx_id>/visibility/', views.set_movement_visibility, name='set_movement_visibility'),
    path('raw-material/label-print/', views.raw_material_label_print, name='raw_material_label_print'),
    path('raw-material/label-reissue/', label_reissue.label_reissue, name='label_reissue'),
    path('raw-material/pallet-label/create/', views.pallet_label_create, name='pallet_label_create'),
    path('raw-material/pallet-label/print/', views.pallet_label_print, name='pallet_label_print'),
    path('api/raw-material-labels/', views.api_raw_material_labels, name='api_raw_material_labels'),
    path('api/part-search/', views.api_part_search, name='api_part_search'),
    path('api/molding-master/lookup/', views.api_molding_master_lookup, name='api_molding_master_lookup'),
    path('api/molding-master/cavity/', views.api_molding_cavity, name='api_molding_cavity'),
    path('molding/loss-excel/', views.molding_loss_excel, name='molding_loss_excel'),
    path('api/labels-for-lot/', views.api_labels_for_lot, name='api_labels_for_lot'),
    path('api/transfer-detail/<int:trx_id>/', views.api_transfer_detail, name='api_transfer_detail'),
    path('api/cancel-stock-move/<int:trx_id>/', views.cancel_stock_move, name='cancel_stock_move'),
    path('api/erp-transfer-preview/', views.api_erp_transfer_preview, name='api_erp_transfer_preview'),
    path('api/erp-transfer-apply/', views.api_erp_transfer_apply, name='api_erp_transfer_apply'),

    # 감사모드 API
    path('api/audit-mode/toggle/', views.api_audit_mode_toggle, name='api_audit_mode_toggle'),
    path('api/audit-mode/set-override/', views.api_audit_mode_set_override, name='api_audit_mode_set_override'),
    path('api/audit-mode/clear-all/', views.api_audit_mode_clear_all, name='api_audit_mode_clear_all'),
    path('api/scan-history/visibility/', views.api_scan_history_visibility, name='api_scan_history_visibility'),

    # 성형 가동률
    path('production/', views.production_main, name='production_main'),

    # 생산기획팀: 시세·환율 조회
    path('planning/market-price/', market_price.market_price, name='market_price'),
    path('planning/market-price/excel/', market_price.market_price_excel, name='market_price_excel'),
    path('planning/resin-order/', resin_order.resin_order, name='resin_order'),
    path('planning/resin-order/excel/', resin_order.resin_order_excel, name='resin_order_excel'),
    path('planning/resin-order/po/draft/', erp_po_register.po_draft, name='resin_order_po_draft'),
    path('planning/resin-order/po/submit/', erp_po_register.po_submit, name='resin_order_po_submit'),
    path('planning/resin-order/po/change/', erp_po_change.po_change, name='resin_order_po_change'),
    path('molding/', views.molding_utilization, name='molding_utilization'),
    path('molding/erp-sync/', views.molding_erp_sync, name='molding_erp_sync'),
    path('molding/settings/', views.molding_settings, name='molding_settings'),
    path('api/molding/save-input/', views.api_molding_save_input, name='api_molding_save_input'),
    path('api/molding/machines/', views.api_molding_machines, name='api_molding_machines'),

    # 성형 가동률 분석 대시보드
    path('molding/analytics/', views.molding_analytics, name='molding_analytics'),
    path('molding/analytics/ai/', views.molding_ai_analysis, name='molding_ai_analysis'),
    path('molding/analytics/report/', molding_report.molding_analytics_report, name='molding_analytics_report'),
    path('molding/analytics/parts/', molding_parts.molding_part_production, name='molding_part_production'),

    # 성형 마스터
    path('molding/master/', views.molding_master_list, name='molding_master_list'),
    path('molding/resin-yield/', resin_yield.resin_yield, name='resin_yield'),
    path('molding/resin-yield/excel/', resin_yield.resin_yield_excel, name='resin_yield_excel'),
    path('molding/master/save/', views.molding_master_save, name='molding_master_save'),
    path('molding/master/delete/', views.molding_master_delete, name='molding_master_delete'),
    path('molding/master/upload/', views.molding_master_upload, name='molding_master_upload'),
    path('molding/master/excel/', views.molding_master_excel, name='molding_master_excel'),
    path('api/molding/master/<int:pk>/', views.api_molding_master_detail, name='api_molding_master_detail'),

    # 금형 MT 관리
    path('mold/mt/', views.mold_mt_dashboard, name='mold_mt_dashboard'),
    path('mold/mt/upload/', views.mold_mt_upload, name='mold_mt_upload'),
    path('mold/mt/add/', views.mold_mt_add, name='mold_mt_add'),
    path('mold/mt/excel/', views.mold_mt_excel, name='mold_mt_excel'),
    path('mold/mt/complete/', views.mold_mt_complete, name='mold_mt_complete'),
    path('mold/mt/settings/', views.mold_mt_settings, name='mold_mt_settings'),
    path('api/mold/mt/<int:pk>/', views.api_mold_mt_detail, name='api_mold_mt_detail'),
    path('api/mold/mt/<int:pk>/edit/', views.api_mold_mt_edit, name='api_mold_mt_edit'),
    path('api/mold/mt/<int:pk>/recalc-log/', views.mold_mt_log_recalc, name='mold_mt_log_recalc'),
    path('api/mold/mt/log/<int:log_id>/delete/', views.mold_mt_log_delete, name='mold_mt_log_delete'),
    path('api/mold/mt/<int:pk>/full-resync/', views.mold_mt_full_resync, name='mold_mt_full_resync'),
    path('mold/mt/erp-sync/', views.mold_mt_erp_sync, name='mold_mt_erp_sync'),
    path('api/mold/mt/from-molding-diff/', views.api_mold_from_molding_diff, name='api_mold_from_molding_diff'),
    path('api/mold/mt/bulk-add-from-molding/', views.api_mold_bulk_add_from_molding, name='api_mold_bulk_add_from_molding'),

    # 재료 이동 요청
    path('transfer-request/', views.transfer_request_list, name='transfer_request_list'),
    path('transfer-request/create/', views.transfer_request_create, name='transfer_request_create'),
    path('transfer-request/<int:pk>/approve/', views.transfer_request_approve, name='transfer_request_approve'),
    path('transfer-request/<int:pk>/reject/', views.transfer_request_reject, name='transfer_request_reject'),
    path('transfer-request/<int:pk>/cancel/', views.transfer_request_cancel, name='transfer_request_cancel'),
    path('transfer-request/<int:pk>/revoke/', views.transfer_request_revoke, name='transfer_request_revoke'),
    path('api/transfer-request/stock/', views.api_transfer_request_stock, name='api_transfer_request_stock'),
    path('api/transfer-request/lots/', views.api_transfer_request_lots, name='api_transfer_request_lots'),
    path('transfer-request/approvers/', views.transfer_request_approver_manage, name='transfer_request_approver_manage'),

    # 금형 수리 의뢰
    path('mold/repair/', views.mold_repair_list, name='mold_repair_list'),
    path('mold/repair/create/', views.mold_repair_create, name='mold_repair_create'),
    path('mold/repair/history/create/', views.mold_repair_history_create, name='mold_repair_history_create'),
    path('mold/repair/<int:pk>/update/', views.mold_repair_update, name='mold_repair_update'),
    path('mold/repair/<int:pk>/delete/', views.mold_repair_delete, name='mold_repair_delete'),
    path('mold/repair/<int:pk>/detail/', views.mold_repair_detail, name='mold_repair_detail'),

    # 발주 요청

    # 업무포털: 회의
    path('portal/notices/save/', portal_notice.notice_save, name='portal_notice_save'),
    path('portal/notices/<int:pk>/save/', portal_notice.notice_save, name='portal_notice_edit'),
    path('portal/notices/<int:pk>/delete/', portal_notice.notice_delete, name='portal_notice_delete'),
    path('portal/budget/', budget.budget, name='budget'),
    path('portal/budget/upload/', budget.budget_upload, name='budget_upload'),
    path('portal/budget/spend/', budget.budget_spend, name='budget_spend'),
    path('portal/budget/spend/<int:pk>/delete/', budget.budget_spend_delete, name='budget_spend_delete'),
    path('portal/budget/target/', budget.budget_target, name='budget_target'),
    path('portal/budget/close/', budget.budget_close, name='budget_close'),
    path('portal/budget/links/', budget_links.budget_links, name='budget_links'),
    path('portal/meetings/', meetings.meeting_list, name='meeting_list'),
    path('portal/meetings/new/', meetings.meeting_edit, name='meeting_new'),
    path('portal/meetings/settings/', meeting_presets.meeting_presets, name='meeting_presets'),
    path('portal/meetings/<int:pk>/live/', meeting_live.meeting_live, name='meeting_live'),
    path('portal/meetings/<int:pk>/live/save/', meeting_live.meeting_live_save, name='meeting_live_save'),
    path('portal/meetings/<int:pk>/close/', meeting_live.meeting_close, name='meeting_close'),
    path('portal/meetings/<int:pk>/reopen/', meeting_live.meeting_reopen, name='meeting_reopen'),
    path('portal/meetings/<int:pk>/end/', meeting_live.meeting_end, name='meeting_end'),
    path('portal/meetings/<int:pk>/unend/', meeting_live.meeting_unend, name='meeting_unend'),
    path('portal/meetings/<int:pk>/next/', meeting_format.meeting_next, name='meeting_next'),
    path('portal/meetings/guest/<str:key>/', meeting_guest.meeting_guest, name='meeting_guest'),
    path('portal/meetings/guest/<str:key>/view/', meeting_guest.meeting_guest_view, name='meeting_guest_view'),
    path('portal/meetings/guest/<str:key>/print/', meeting_guest.meeting_guest_print, name='meeting_guest_print'),
    path('portal/meetings/guest/<str:key>/live/', meeting_guest.meeting_guest_live, name='meeting_guest_live'),
    path('portal/meetings/guest/<str:key>/live/save/', meeting_guest.meeting_guest_live_save, name='meeting_guest_live_save'),
    path('portal/meetings/guest/<str:key>/image/<int:pk>/', meeting_guest.meeting_guest_image, name='meeting_guest_image'),
    path('portal/meetings/guest/<str:key>/file/<int:pk>/', meeting_guest.meeting_guest_file, name='meeting_guest_file'),
    path('portal/meetings/file/<int:pk>/', meeting_files.meeting_file, name='meeting_file'),
    path('portal/meetings/file/<int:pk>/delete/', meeting_files.meeting_file_delete, name='meeting_file_delete'),
    path('portal/meetings/<int:pk>/files/', meeting_files.meeting_file_upload, name='meeting_file_upload'),
    path('portal/meetings/<int:pk>/guest-link/', meeting_guest.meeting_guest_reset, name='meeting_guest_reset'),
    path('portal/meetings/image/', meetings.meeting_image_upload, name='meeting_image_upload'),
    path('portal/meetings/image/<int:pk>/', meetings.meeting_image, name='meeting_image'),
    path('portal/meetings/<int:pk>/', meetings.meeting_detail, name='meeting_detail'),
    path('portal/meetings/<int:pk>/edit/', meetings.meeting_edit, name='meeting_edit'),
    path('portal/meetings/<int:pk>/print/', meetings.meeting_print, name='meeting_print'),
    path('portal/meetings/<int:pk>/invite/', meetings.meeting_invite, name='meeting_invite'),
    path('portal/meetings/<int:pk>/delete/', meetings.meeting_delete, name='meeting_delete'),
    path('portal/meetings/<int:pk>/comment/', meetings.meeting_comment, name='meeting_comment'),
    path('portal/meetings/comment/<int:pk>/delete/', meetings.meeting_comment_delete, name='meeting_comment_delete'),
]
