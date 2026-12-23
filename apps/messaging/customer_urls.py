from django.urls import path

from . import views

app_name = 'customer_messages'

urlpatterns = [
    path('', views.customer_messages, name='index'),
    path('send/', views.customer_messages_send, name='send'),
    path('api/', views.customer_messages_api, name='api'),
    path('read/', views.customer_messages_read, name='read'),
]
