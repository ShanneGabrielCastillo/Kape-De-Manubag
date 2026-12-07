# Gunicorn configuration for the office Docker deployment
# (compose.production.yaml runs `gunicorn --config gunicorn.conf.py`).
#
# WHY GTHREAD (not gevent):
# gthread gives each request its own OS thread from a thread pool, so a
# handful of concurrent staff pages (dashboard, POS, kitchen board) are
# served without queueing behind one another on a single worker. Unlike
# gevent, gthread does NOT monkey-patch Python, so it is fully compatible
# with psycopg (the Postgres driver we use). gevent was tried first but
# caused DatabaseError: "DatabaseWrapper objects created in a thread can
# only be used in that same thread" because gevent's monkey-patching
# conflicts with psycopg's internal connection model.

import os

# Worker class: gthread — OS threads, no monkey-patching, psycopg-safe.
worker_class = "gthread"

# Threads per worker: each thread handles one request. 4 threads means 4
# concurrent requests can be served simultaneously, which is enough for the
# dashboard, POS, and kitchen board to be open at once alongside normal page
# navigations.
threads = 4

# Workers: WEB_CONCURRENCY when set (compose.production.yaml sets 1).
workers = int(os.environ.get("WEB_CONCURRENCY", 1))

# Timeout: worker-heartbeat watchdog. With gthread, this measures whether the
# worker process is still communicating, not how long an individual request
# takes. 0 would disable the watchdog entirely and let a wedged worker live
# forever. Override with GUNICORN_TIMEOUT and verify the chosen value in the
# local Docker rehearsal.
timeout = int(os.environ.get("GUNICORN_TIMEOUT", "120"))

# Keep-alive: how long to wait for the next request on a keep-alive connection.
keepalive = 5

# Bind address: Render exposes the port via the PORT environment variable.
bind = f"0.0.0.0:{os.environ.get('PORT', '10000')}"

# Access/error logs to the container's stdout/stderr so `docker logs` and
# platform log collectors see them. Gunicorn treats "-" as stdout/stderr.
accesslog = "-"
errorlog = "-"

# Do not put the request line, path, query string, Referer, or User-Agent in
# access logs: tracking tokens are bearer credentials embedded in the tracker,
# receipt, and GCash URL paths. Keep useful non-sensitive diagnostics instead
# (client, time, method, status, bytes, request time). The reverse proxy and
# hosting platform have their own access logs and must be configured or
# verified separately.
access_log_format = '%(h)s %(t)s "%(m)s" %(s)s %(b)s %(L)s'
