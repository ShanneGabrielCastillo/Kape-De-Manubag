"""Test-only authentication helpers for mandatory Email OTP.

This module is imported only by tests.  Production code must never import it.
It does not bypass production security: ``login_with_email_otp`` exercises the
real login and verification endpoints with a mocked email transport, and
``establish_otp_proof`` uses Django's normal test session login plus the same
proof record written by ``email_otp.create_session_proof``.
"""
import re
import uuid
from types import SimpleNamespace
from unittest import mock

from apps.accounts import email_otp
from apps.accounts.models import CustomUser

OTP_RE = re.compile(r'\b\d{6}\b')
VERIFY_URL = '/accounts/email-otp/verify/'
DEFAULT_PASSWORD = 'kdm-email-otp-test-pass-1'


def unique_email(prefix='user'):
    """Return a unique, syntactically valid email address for tests."""
    return f'{prefix}.{uuid.uuid4().hex}@example.com'


def make_user(username=None, *, email=None, role='customer',
              password=DEFAULT_PASSWORD, **extra):
    """Create a test user with a unique email unless one is supplied.

    An explicit email value is always preserved, including deliberately blank
    or invalid values used by validation tests.
    """
    if username is None:
        username = f'user_{uuid.uuid4().hex[:12]}'
    if email is None:
        email = unique_email(username)
    return CustomUser.objects.create_user(
        username=username,
        email=email,
        password=password,
        role=role,
        **extra,
    )


def extract_otp(text):
    """Extract the six-digit code from a rendered OTP email body."""
    match = OTP_RE.search(text or '')
    if match is None:
        raise AssertionError('OTP email body did not contain a six-digit code')
    return match.group(0)


class CapturedEmailTransport:
    """Fake shared email transport that records sends in memory."""

    def __init__(self):
        self.sent = []

    def __call__(self, recipient, subject, text, **kwargs):
        self.sent.append({
            'recipient': recipient,
            'subject': subject,
            'text': text,
            'idempotency_key': kwargs.get('idempotency_key'),
            'timeout': kwargs.get('timeout'),
            'user_agent': kwargs.get('user_agent'),
        })
        return f're_test_{len(self.sent)}'

    @property
    def last_otp(self):
        return extract_otp(self.sent[-1]['text'])


def patched_email_transport():
    """Return ``(capture, patcher)`` for the shared Resend transport."""
    capture = CapturedEmailTransport()
    patcher = mock.patch(
        'kape_de_manubag.email_transport.send_email',
        side_effect=capture,
    )
    return capture, patcher


def login_with_email_otp(client, user, *, password=DEFAULT_PASSWORD,
                         login_url='/accounts/login/'):
    """Log a test client in through the real password + Email OTP flow.

    The email transport is mocked; no real email is sent.  Starts from an
    anonymous session, submits credentials, reads the code from the captured
    email, verifies it through the real view, and asserts authentication.
    """
    if client.session.get('_auth_user_id'):
        client.logout()
    capture = CapturedEmailTransport()
    with mock.patch(
        'kape_de_manubag.email_transport.send_email',
        side_effect=capture,
    ):
        response = client.post(login_url, {
            'username': user.get_username(),
            'password': password,
        })
        if response.status_code != 302:
            raise AssertionError(
                'Login did not redirect to email OTP verification '
                f'(status={response.status_code}).',
            )
        if not capture.sent:
            raise AssertionError('Login did not trigger an OTP email.')
        response = client.post(VERIFY_URL, {'otp': capture.last_otp})
        if response.status_code != 302:
            raise AssertionError(
                'OTP verification did not succeed '
                f'(status={response.status_code}).',
            )
    if '_auth_user_id' not in client.session:
        raise AssertionError('OTP verification did not create a session.')
    request = SimpleNamespace(user=user, session=client.session)
    if not email_otp.validate_session_proof(request, user):
        raise AssertionError('OTP verification did not create a valid proof.')
    return response


def establish_otp_proof(client, user):
    """Create a valid test session for tests that do not test login itself.

    Uses Django's normal ``force_login`` session fields and writes the same
    server-side proof structure as the production service.  The user's current
    database ``auth_version`` is used.
    """
    current = CustomUser.objects.get(pk=user.pk)
    client.force_login(current)
    session = client.session
    email_otp.create_session_proof(
        SimpleNamespace(session=session), current,
    )
    session.save()
    if current.is_active:
        request = SimpleNamespace(user=current, session=client.session)
        if not email_otp.validate_session_proof(request, current):
            raise AssertionError('Could not establish a valid OTP proof.')
    return session
