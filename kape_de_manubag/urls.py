"""
URL Configuration for Kape De Manubag System
"""
import re

from django.contrib import admin
from django.urls import path, include, re_path
from django.conf import settings
from kape_de_manubag import health, media_views
from apps.accounts.admin_login import admin_login

urlpatterns = [
    # Mount the guarded login ahead of the stock admin URLs so only the
    # login entry point is wrapped; every other admin route is unchanged.
    path('admin/login/', admin_login),
    path('admin/', admin.site.urls),
    path('health/', health.health_check, name='health'),
    path('', include('apps.menu.urls')),
    path('accounts/', include('apps.accounts.urls')),
    path('customers/messages/', include('apps.messaging.customer_urls')),
    path('customers/', include('apps.customers.urls')),
    path('orders/', include('apps.orders.urls')),
    path('dashboard/', include('apps.dashboard.urls')),
    path('inventory/', include('apps.inventory.urls')),
    path('finance/', include('apps.finance.urls')),
    path('realtime/', include('apps.realtime.urls')),
    path('reports/', include('apps.reports.urls')),
    path('chatbot/', include('apps.chatbot.urls')),
    path('kitchen/', include('apps.kitchen.urls')),
    path('messages/manage/', include('apps.messaging.urls')),
    path('audit/', include('apps.audit.urls')),
]

# Media serving.  django.conf.urls.static.static() is deliberately NOT used:
# it is DEBUG-only and it would expose every subdirectory of MEDIA_ROOT,
# including GCash payment screenshots and profile images.  The views in
# media_views.py serve public media from an explicit directory allowlist and
# private media only after authorization.  Both routes are registered in every
# environment so behaviour is identical in development and production.
#
# NOTE: /private-media/ is the only URL a browser ever sees for private media.
# media_views.private_media authorizes the request and streams the bytes back
# from whichever private backend is configured (authenticated Cloudinary or the
# local filesystem), so no Cloudinary URL -- signed or unsigned -- is ever
# exposed to the client.
_MEDIA_PATH_PREFIX = re.escape(settings.MEDIA_URL.lstrip('/'))
_PRIVATE_MEDIA_PATH_PREFIX = re.escape(settings.PRIVATE_MEDIA_URL.lstrip('/'))

urlpatterns += [
    re_path(
        rf'^{_MEDIA_PATH_PREFIX}(?P<path>.*)$',
        media_views.public_media,
        name='public_media',
    ),
    re_path(
        rf'^{_PRIVATE_MEDIA_PATH_PREFIX}(?P<path>.*)$',
        media_views.private_media,
        name='private_media',
    ),
]

# NOTE: /health/ is intentionally public and registered above; it must never
# require authentication or expose sensitive information (see health.py).
# /private-media/ is intentionally NOT exempt from MFA enforcement.

# Customize admin site
admin.site.site_header = "Kape De Manubag Admin"
admin.site.site_title = "KDM Admin"
admin.site.index_title = "Welcome to Kape De Manubag Administration"
