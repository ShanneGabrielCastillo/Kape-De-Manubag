from django.urls import path
from . import views

app_name = 'orders'

urlpatterns = [
    # Customer-facing
    path('cart/', views.cart_view, name='cart'),
    path('cart/add/<int:product_id>/', views.add_to_cart, name='add_to_cart'),
    path('cart/update/<int:item_id>/', views.update_cart, name='update_cart'),
    path('cart/remove/<int:item_id>/', views.remove_from_cart, name='remove_from_cart'),
    path('cart/clear/', views.clear_cart, name='clear_cart'),
    path('checkout/', views.checkout_view, name='checkout'),
    path('success/<int:pk>/', views.order_success, name='order_success'),

    # Payment-first flow: customer waiting page (reached immediately after checkout)
    path('waiting/<str:tracking_token>/', views.payment_waiting, name='payment_waiting'),
    path('api/waiting/<str:tracking_token>/', views.api_payment_waiting_status, name='api_payment_waiting_status'),

    # Customer GCash payment submission (public, gated by tracking_token in POST body)
    path('waiting/<str:tracking_token>/submit-gcash/', views.submit_gcash_payment, name='submit_gcash_payment'),

    # Staff/Cashier
    path('manage/', views.order_list, name='order_list'),
    path('manage/<int:pk>/', views.order_detail, name='order_detail'),
    path('manage/<int:pk>/status/', views.update_order_status, name='update_status'),
    path('manage/<int:pk>/payment/', views.process_payment, name='process_payment'),
    path('manage/<int:pk>/accept/', views.accept_order, name='accept_order'),
    path('manage/<int:pk>/gcash/verify/', views.verify_gcash_payment, name='verify_gcash_payment'),
    path('manage/<int:pk>/gcash/reject/', views.reject_gcash_payment, name='reject_gcash_payment'),
    path('manage/<int:pk>/gcash-details/', views.gcash_payment_detail, name='gcash_payment_detail'),
    path('manage/<int:pk>/receipt/', views.print_receipt, name='print_receipt'),
    path('pos/', views.cashier_pos, name='pos'),
    path('pos/create/', views.create_pos_order, name='create_pos_order'),
    path('pos/draft-status/', views.pos_draft_status, name='pos_draft_status'),
    path('api/packaging-fee/', views.packaging_fee_preview, name='packaging_fee_preview'),

    # Queue / Tracker — public customer endpoints use the secure tracking_token
    # rather than the predictable order_number.  The token is URL-safe base64
    # (~43 characters) and cannot be enumerated from the order number.
    path('track/<str:tracking_token>/', views.order_tracker, name='order_tracker'),
    # Phase 4: customer delivery quotation view / accept / reject
    path('track/<str:tracking_token>/quotation/', views.customer_delivery_quotation, name='customer_delivery_quotation'),
    path('track/<str:tracking_token>/quotation/accept/', views.customer_delivery_quotation_accept, name='customer_delivery_quotation_accept'),
    path('track/<str:tracking_token>/quotation/reject/', views.customer_delivery_quotation_reject, name='customer_delivery_quotation_reject'),
    # Customer digital receipts — available only after payment is confirmed.
    # Both endpoints are gated server-side by order.is_paid via the same
    # tracking_token mechanism as the rest of the customer-facing tracker.
    path('track/<str:tracking_token>/receipt/', views.customer_receipt, name='customer_receipt'),
    path('track/<str:tracking_token>/receipt/pdf/', views.customer_receipt_pdf, name='customer_receipt_pdf'),
    path('queue-board/', views.queue_board, name='queue_board'),
    path('api/track/<str:tracking_token>/', views.api_track_order, name='api_track_order'),
    path('api/queue-board/', views.api_queue_board, name='api_queue_board'),
    path('manage/<int:pk>/advance/', views.quick_status_advance, name='quick_status_advance'),

    # Phase 3: Staff delivery quotation list and submit (admin + cashier)
    path('manage/delivery-quotations/', views.delivery_quotation_list, name='delivery_quotation_list'),
    path('manage/<int:pk>/delivery-quotation/', views.delivery_quotation_submit, name='delivery_quotation_submit'),
    # Phase 4: Staff delivery confirmation and COD collection (admin + cashier)
    path('manage/<int:pk>/delivery-confirm/', views.delivery_order_confirm, name='delivery_order_confirm'),
    path('manage/<int:pk>/cod-collect/', views.delivery_cod_collect, name='delivery_cod_collect'),

    # Phase 2: Delivery zone management (view: cashier+admin; manage: admin only)
    path('manage/delivery-zones/', views.delivery_zone_list, name='delivery_zone_list'),
    path('manage/delivery-zones/create/', views.delivery_zone_create, name='delivery_zone_create'),
    path('manage/delivery-zones/<int:pk>/edit/', views.delivery_zone_edit, name='delivery_zone_edit'),
    path('manage/delivery-zones/<int:pk>/toggle/', views.delivery_zone_toggle_active, name='delivery_zone_toggle_active'),

    # Mobile badge — staff-only, returns awaiting_payment order ids + count
    path('api/awaiting-count/', views.api_awaiting_payment_count, name='api_awaiting_count'),

    # Staff polling API (read-only). Namespaced under api/live/ so the
    # polling middleware allowlist can match exactly these endpoints.
    path('api/live/baseline/', views.order_live_baseline, name='order_live_baseline'),
    path('api/live/', views.order_live_feed, name='order_live_feed'),
]
