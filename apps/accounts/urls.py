from django.urls import path
from . import email_otp_views, mfa_views, session_views, views

app_name = 'accounts'

urlpatterns = [
    path('login/', views.login_view, name='login'),
    path('register/', views.register_view, name='register'),
    path('logout/', views.logout_view, name='logout'),
    # ── Email OTP (mandatory login verification) ─────────────────────────────
    path('email-otp/verify/', email_otp_views.email_otp_verify,
         name='email_otp_verify'),
    path('email-otp/resend/', email_otp_views.email_otp_resend,
         name='email_otp_resend'),
    path('email-otp/cancel/', email_otp_views.email_otp_cancel,
         name='email_otp_cancel'),
    path('profile/', views.profile_view, name='profile'),
    # ── Staff session status / explicit continuation ─────────────────────────
    path('session/status/', session_views.staff_session_status,
         name='staff_session_status'),
    path('session/continue/', session_views.staff_session_continue,
         name='staff_session_continue'),
    path('staff/', views.staff_list, name='staff_list'),
    path('staff/create/', views.staff_create, name='staff_create'),
    path('staff/<int:pk>/toggle/', views.staff_toggle, name='staff_toggle'),
    # ── Password management ───────────────────────────────────────────────────
    path('password/change/', views.change_password, name='password_change'),
    path('password/reset/', views.password_reset_request, name='password_reset'),
    path('password/reset/done/', views.password_reset_done, name='password_reset_done'),
    path('password/reset/<uidb64>/<token>/', views.password_reset_confirm, name='password_reset_confirm'),
    # ── Two-factor authentication (Phase 5D) ────────────────────────────────
    path('mfa/setup/', mfa_views.mfa_setup, name='mfa_setup'),
    path('mfa/challenge/', mfa_views.mfa_challenge, name='mfa_challenge'),
    path('mfa/manage/', mfa_views.mfa_manage, name='mfa_manage'),
    path('mfa/disable/', mfa_views.mfa_disable, name='mfa_disable'),
    path('mfa/recovery-codes/regenerate/', mfa_views.mfa_regenerate_recovery_codes,
         name='mfa_regenerate_recovery_codes'),
    # ── Email change (Phase 6 Step 4) ────────────────────────────────────────
    path('email/change/', views.change_email_view, name='email_change'),
    path('email/confirm/<str:token>/', views.confirm_email_change, name='email_change_confirm'),
]
