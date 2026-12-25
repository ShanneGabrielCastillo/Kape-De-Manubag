from django.urls import path

from apps.accounts import session_views

from . import views

app_name = 'customers'

urlpatterns = [
    path('', views.customer_home, name='home'),
    path('addresses/', views.address_list, name='address_list'),
    path('addresses/add/', views.address_add, name='address_add'),
    path('addresses/<int:pk>/edit/', views.address_edit, name='address_edit'),
    path('addresses/<int:pk>/delete/', views.address_delete, name='address_delete'),
    path(
        'addresses/<int:pk>/default/',
        views.address_set_default,
        name='address_set_default',
    ),
    path(
        'session/status/',
        session_views.customer_session_status,
        name='session_status',
    ),
    path(
        'session/continue/',
        session_views.customer_session_continue,
        name='session_continue',
    ),
    path('orders/', views.order_list, name='order_list'),
    path('orders/<int:pk>/', views.order_detail, name='order_detail'),
    path('orders/<int:pk>/cancel/', views.order_cancel, name='order_cancel'),
    path(
        'close-account/',
        views.customer_close_account,
        name='close_account',
    ),
]
