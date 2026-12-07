"""URL routes for the realtime app.

Stage 2 replaced Server-Sent Events with HTTP polling, so the three legacy
streaming routes were removed:

    stream/          (event_stream)
    track/           (customer_order_stream)
    kitchen-stream/  (kitchen_event_stream)

The module stays (with no patterns) so the ``realtime`` namespace and the
``path('realtime/', include('apps.realtime.urls'))`` entry in the project
URLconf remain valid while the app still provides the broker and its signal
receivers.
"""

app_name = 'realtime'

urlpatterns = []
