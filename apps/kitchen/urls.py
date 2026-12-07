from django.urls import path
from . import views

app_name = 'kitchen'

urlpatterns = [
    path('', views.kitchen_orders, name='orders'),
    # Stage 2: short-lived polling snapshot for the kitchen board.
    path('api/orders/', views.api_kitchen_orders, name='api_orders'),
    path('orders/<int:pk>/ready/', views.mark_order_ready, name='mark_ready'),
]
