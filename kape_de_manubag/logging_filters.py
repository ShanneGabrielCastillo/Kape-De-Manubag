"""Logging filters for Stage 2 sensitive-value redaction.

Tracking tokens are bearer credentials embedded in customer-facing URL paths
(``/orders/track/<token>/...`` and ``/orders/waiting/<token>/...``). Django's
request logger records ``request.path`` for 4xx/5xx responses, so a safe
application log line can still leak the token through the framework logging
layer. This filter redacts the token segment before any handler formats the
record.

The filter does not cover the reverse proxy's own access log. Gunicorn's
access-log format is hardened separately in ``gunicorn.conf.py``; the hosting
platform/proxy must be configured or verified independently.
"""
import logging
import re


# Match the known tracking/payment URL prefixes, then one URL-safe token
# segment. Tokens are generated with secrets.token_urlsafe(32) and are 43
# characters, but the minimum is deliberately conservative so malformed or
# legacy tokens are redacted too.
_TRACKING_TOKEN_PATH_RE = re.compile(
    r'(?P<prefix>/(?:orders/)?(?:api/)?(?:track|waiting)/)'
    r'[A-Za-z0-9_-]{20,}(?=/|$|[?\s])'
)

REDACTED = '[REDACTED]'


def redact_tracking_token(value):
    """Return *value* with any tracking-token path segment redacted."""
    if not isinstance(value, str):
        return value
    return _TRACKING_TOKEN_PATH_RE.sub(
        lambda match: f'{match.group("prefix")}{REDACTED}', value,
    )


class RedactTrackingTokenFilter(logging.Filter):
    """Redact tracking tokens from a LogRecord's message and arguments.

    Filtering mutates the record rather than the handler output so the same
    protection applies to every configured handler (console, rotating files,
    test capture handlers) without changing the log format or severity.
    """

    def filter(self, record):
        if isinstance(record.msg, str):
            record.msg = redact_tracking_token(record.msg)

        if isinstance(record.args, tuple):
            record.args = tuple(
                redact_tracking_token(arg) for arg in record.args
            )
        elif isinstance(record.args, dict):
            record.args = {
                key: redact_tracking_token(value)
                for key, value in record.args.items()
            }

        return True
