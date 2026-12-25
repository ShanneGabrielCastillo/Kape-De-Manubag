from django.urls import path

from . import views

app_name = 'messaging'

urlpatterns = [
    path('', views.inbox, name='inbox'),
    path('api/unread/', views.api_unread, name='api_unread'),
    path('<int:pk>/', views.conversation_detail, name='conversation'),
    path('<int:pk>/send/', views.conversation_send, name='conversation_send'),
    path('<int:pk>/api/', views.conversation_api, name='conversation_api'),
    path('<int:pk>/read/', views.conversation_read, name='conversation_read'),
    path('<int:pk>/close/', views.conversation_close, name='conversation_close'),
    path('<int:pk>/reopen/', views.conversation_reopen, name='conversation_reopen'),
]
