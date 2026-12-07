"""Realtime views — SSE streaming removed (Stage 2, review finding C1).

Browser live updates are now served by short-lived HTTP polling
(``static/js/polling.js``, ``static/js/order_feed.js`` and the JSON polling
endpoints in ``apps/orders``, ``apps/kitchen`` and ``apps/dashboard``).

The three legacy Server-Sent Events streams that used to live here had no
remaining consumer and were removed together with their routes:

    /realtime/stream/          (event_stream)
    /realtime/track/           (customer_order_stream)
    /realtime/kitchen-stream/  (kitchen_event_stream)

This module intentionally defines no view functions. The ``realtime`` app is
still installed because ``apps.realtime.broker`` (the in-memory pub/sub bus)
and ``apps.realtime.signals`` (the order/inventory broadcast receivers) remain
in use; nothing else should import this module.
"""
