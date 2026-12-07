"""
Lightweight in-process event broker.

Stage 2 replaced Server-Sent Events with HTTP polling, so this broker no
longer has a production consumer; polling endpoints are authoritative. It
is retained because the signal receivers still publish through it and the
tests subscribe to verify payload/commit semantics. Works only within one
worker process: if a live subscriber is ever added at multi-worker scale,
this would need Redis pub/sub — not needed at current scope.
"""
import queue
import threading
import time

_lock = threading.Lock()
_subscribers = []


def subscribe():
    q = queue.Queue(maxsize=50)
    with _lock:
        _subscribers.append(q)
    return q


def unsubscribe(q):
    with _lock:
        if q in _subscribers:
            _subscribers.remove(q)


def publish(event_type, data):
    with _lock:
        # No subscriber: skip building and enqueuing the event. This is the
        # normal production state after the SSE removal, so it keeps the
        # remaining publish() call sites effectively free.
        if not _subscribers:
            return
        payload = {
            'event':     event_type,
            'data':      data,
            'timestamp': time.time(),
        }
        for q in list(_subscribers):
            try:
                q.put_nowait(payload)
            except queue.Full:
                try:
                    q.get_nowait()
                    q.put_nowait(payload)
                except queue.Empty:
                    pass


def subscriber_count():
    with _lock:
        return len(_subscribers)
