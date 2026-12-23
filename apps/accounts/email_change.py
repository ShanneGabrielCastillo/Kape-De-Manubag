"""Email-change token creation and verification (Phase 6 Step 4).

Tokens are signed with Django's signing framework bound to the account,
proposed address, password state, and current email so that expiry (24 h),
password changes, and superseding change requests all invalidate them.
No server-side storage is required.
"""
from django.core import signing
from django.utils.crypto import constant_time_compare, salted_hmac

from .models import normalize_email

EMAIL_CHANGE_SALT = 'accounts.email_change.v1'
EMAIL_CHANGE_PW_SALT = 'accounts.email_change.pw_state.v1'
EMAIL_CHANGE_MAX_AGE_SECONDS = 24 * 60 * 60  # 24 hours


def _password_state_digest(user):
    """HMAC-SHA256 digest of the user's current password hash.

    Changes whenever the password changes.  The raw hash is never included
    in the token.
    """
    return salted_hmac(
        EMAIL_CHANGE_PW_SALT,
        user.password,
        algorithm='sha256',
    ).hexdigest()


def make_email_change_token(user, new_email):
    """Return a signed, compressed token for the proposed email change."""
    payload = {
        'v': 1,
        'uid': user.pk,
        'email': normalize_email(new_email),          # stripped, case-preserved
        'pw': _password_state_digest(user),           # changes on password change
        'ce': user.email.strip().casefold(),          # casefolded current email
    }
    return signing.dumps(payload, salt=EMAIL_CHANGE_SALT, compress=True)


def decode_email_change_token(token):
    """Decode and return the payload dict, or raise signing.BadSignature /
    signing.SignatureExpired.  Callers must check expiry via max_age.

    Raises ``signing.BadSignature`` if the decoded payload is not a dict,
    so callers never receive a type they did not expect.
    """
    payload = signing.loads(
        token, salt=EMAIL_CHANGE_SALT,
        max_age=EMAIL_CHANGE_MAX_AGE_SECONDS,
    )
    if not isinstance(payload, dict):
        raise signing.BadSignature('email-change token payload is not a dict')
    return payload


def verify_password_state(user, payload):
    """Return True if the payload's pw digest matches the user's current hash."""
    return constant_time_compare(
        _password_state_digest(user), payload.get('pw', '')
    )
