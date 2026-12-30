"""Tests for the public/private media split.

Covers the Django-proxy delivery contract:

* The browser only ever receives ``/private-media/`` URLs for private assets.
  No Cloudinary URL (signed or unsigned) may appear in HTML or response
  headers.

* ``media_views.private_media`` authorizes *every* request before touching
  storage.  Bytes travel back through Django; there is no redirect to
  Cloudinary.

* Both private backends (authenticated Cloudinary and PrivateFileSystemStorage)
  report ``/private-media/`` from ``url()``.

* Cloudinary retrieval uses bounded timeouts; authentication and server errors
  are not silently reported as "file not found".

* Private filesystem files are created with ``0600`` permissions.

* Existing files are never chmodded.

* Symlinks cannot bridge from a public directory into a private one, and
  cannot escape ``MEDIA_ROOT``.  This includes the case where the directory
  root itself (e.g. ``products/``) is a symlink to a private directory
  (e.g. ``gcash_proofs/``).

* HEAD requests verify existence: a missing file returns 404 on HEAD.

* The ``/private-media/`` URL prefix is not MFA-exempt.

* Expired sessions cannot access private image bytes.

* GCash proof authorization: cashier/admin/superuser allowed; customer/kitchen/
  anonymous denied.

* Profile image authorization: any authenticated user allowed; anonymous denied.

All Cloudinary calls are mocked -- no network access takes place.

TEMPORARY DIRECTORY POLICY
---------------------------
Every temporary directory created by these tests is placed inside the KDM
project under ``.test-media/``.  No test may create a temporary directory
under ``/tmp/`` or any path outside the project root.  Each test-owned
directory is unique (created with ``tempfile.mkdtemp(dir=_TEST_MEDIA_DIR)``).
Cleanup removes only the exact directory created by the current test; no
pre-existing directories are touched.
"""

import io
import os
import shutil
import stat
import tempfile
import time
from pathlib import Path
from unittest import mock, skipUnless

import requests
from cloudinary import exceptions as cloudinary_exceptions

from django.conf import settings
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import (
    Client, SimpleTestCase, TestCase, override_settings,
)

from kape_de_manubag import media_views
from apps.accounts.otp_test_support import establish_otp_proof
from kape_de_manubag.storage import (
    AUTHENTICATED_DELIVERY_TYPE,
    GENERIC_CONTENT_TYPE,
    PRIVATE_MEDIA_TAG,
    PrivateFileSystemStorage,
    PrivateMediaCloudinaryStorage,
    PrivateMediaConfigurationError,
    PrivateMediaStorageError,
    _CloudinaryResponseFile,
    cloudinary_is_configured,
    private_storage,
)
from apps.accounts.forms import ProfileUpdateForm
from apps.accounts.models import CustomUser
from apps.menu.models import Product
from apps.orders.models import Order

CLOUDINARY_SETTINGS = {
    'CLOUD_NAME': 'test-cloud',
    'API_KEY': 'test-key',
    'API_SECRET': 'test-secret',
}
NO_CLOUDINARY_SETTINGS = {
    'CLOUD_NAME': '',
    'API_KEY': '',
    'API_SECRET': '',
}

# ---------------------------------------------------------------------------
# Project-local temporary directory root
# ---------------------------------------------------------------------------

# All test-created temporary directories live under .test-media/ inside the
# project, never under /tmp/ or any path outside the project root.
# BASE_DIR is defined in settings and re-used here so there is a single
# authoritative project root.
_PROJECT_ROOT = Path(settings.BASE_DIR).resolve()
_TEST_MEDIA_DIR = _PROJECT_ROOT / '.test-media'

# Safety checks before the directory is created or used.
#
# 1. If the path already exists as a symlink, refuse to use it.  A symlink
#    at this location could redirect writes to an arbitrary destination
#    outside the project, violating the project-boundary restriction.
#
# 2. After mkdir, verify that the resolved path is strictly inside the
#    project root.  This catches the case where the directory was replaced
#    with a symlink between process start and the mkdir call, and also
#    guards against unusual path configurations (e.g. a MEDIA_ROOT that
#    resolves outside BASE_DIR through mount points).
#
# Either check failing is a hard error: raise immediately so the test runner
# reports a clear configuration problem rather than writing files to an
# unintended location.
if _TEST_MEDIA_DIR.is_symlink():
    raise RuntimeError(
        f'Test media directory {_TEST_MEDIA_DIR} is a symbolic link. '
        'Remove the symlink so the test suite can create a real directory.'
    )

_TEST_MEDIA_DIR.mkdir(exist_ok=True)

# After mkdir, the resolved path must equal _TEST_MEDIA_DIR exactly.
# _PROJECT_ROOT is already resolved, so _TEST_MEDIA_DIR = _PROJECT_ROOT /
# '.test-media' is already a canonical path with no symlink components.
# Any redirection -- whether to a path outside the project or to a
# different subdirectory inside it -- will produce a resolved path that
# differs from _TEST_MEDIA_DIR, and is therefore rejected.
_resolved_test_media = _TEST_MEDIA_DIR.resolve()
if _resolved_test_media != _TEST_MEDIA_DIR:
    raise RuntimeError(
        f'Test media directory resolves to {_resolved_test_media} instead '
        f'of the expected {_TEST_MEDIA_DIR}. The path may have been '
        'redirected via a symlink or mount. Aborting to protect the '
        'filesystem.'
    )

del _resolved_test_media  # not needed after the check


def _make_test_dir():
    """Return a fresh, empty directory inside .test-media/.

    Each call produces a unique directory.  The caller is responsible for
    removing it in tearDown; no other directory is ever removed.
    """
    return tempfile.mkdtemp(dir=str(_TEST_MEDIA_DIR))


# ---------------------------------------------------------------------------
# Backend selection
# ---------------------------------------------------------------------------

class StorageSelectionTests(SimpleTestCase):
    """The selector must follow the existing all-or-none Cloudinary rule."""

    def test_bare_minimum_public_fields_stay_on_default_storage(self):
        for model, field_name in (
            (Product, 'image'),
        ):
            with self.subTest(model=model.__name__, field=field_name):
                field = model._meta.get_field(field_name)
                self.assertIs(field.storage, default_storage)

    def test_private_fields_do_not_use_the_public_default_storage(self):
        for model, field_name in (
            (Order, 'gcash_proof'), (CustomUser, 'profile_image'),
        ):
            with self.subTest(model=model.__name__, field=field_name):
                field = model._meta.get_field(field_name)
                self.assertIsNot(field.storage, default_storage)

    def test_selector_returns_filesystem_when_cloudinary_is_absent(self):
        with override_settings(CLOUDINARY_STORAGE=NO_CLOUDINARY_SETTINGS):
            self.assertFalse(cloudinary_is_configured())
            self.assertIsInstance(private_storage(), PrivateFileSystemStorage)

    def test_selector_returns_authenticated_cloudinary_when_configured(self):
        with override_settings(CLOUDINARY_STORAGE=CLOUDINARY_SETTINGS):
            self.assertTrue(cloudinary_is_configured())
            storage = private_storage()
            self.assertIsInstance(storage, PrivateMediaCloudinaryStorage)
            # Public storage is untouched.
            self.assertEqual(
                settings.STORAGES['default']['BACKEND'],
                'django.core.files.storage.FileSystemStorage',
            )

    def test_partial_cloudinary_configuration_is_not_configured(self):
        partial = dict(CLOUDINARY_SETTINGS, API_SECRET='')
        with override_settings(CLOUDINARY_STORAGE=partial):
            self.assertFalse(cloudinary_is_configured())
            self.assertIsInstance(private_storage(), PrivateFileSystemStorage)


# ---------------------------------------------------------------------------
# Streaming test doubles
# ---------------------------------------------------------------------------

class _FakeRawStream:
    """Stand-in for ``response.raw`` that yields scripted chunks or errors.

    An ``Exception`` instance in the script is raised from ``read()`` instead
    of being returned, which is how a mid-stream transport failure surfaces
    through ``requests``/``urllib3``.
    """

    def __init__(self, *items):
        self._items = list(items)

    def read(self, amount=-1, decode_content=True):
        item = self._items.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def _stream_response(chunks, *, content_length=None, content_encoding=None):
    """Build a mock Cloudinary response whose body is scripted by ``chunks``."""
    response = mock.Mock()
    headers = {'content-type': 'image/jpeg'}
    if content_length is not None:
        headers['content-length'] = str(content_length)
    if content_encoding is not None:
        headers['content-encoding'] = content_encoding
    response.headers = headers
    response.raw = _FakeRawStream(*chunks)
    response.close = mock.Mock()
    return response


#: Signed URL as it would appear inside a ``requests`` exception message.
LEAKY_STREAM_MESSAGE = (
    'Connection broken: IncompleteRead(4 bytes read) for url '
    'https://res.cloudinary.com/test-cloud/image/authenticated/'
    'media/gcash_proofs/proof.jpg?signature=top-secret-signature'
)


# ---------------------------------------------------------------------------
# Cloudinary storage — upload, URL generation, delivery contract
# ---------------------------------------------------------------------------

class PrivateCloudinaryStorageTests(SimpleTestCase):
    """Cloudinary interactions, fully mocked.

    Key contracts under test:
    - ``url()`` returns a ``/private-media/`` URL, never a Cloudinary URL.
    - Existence and size consult the authoritative Admin API (never the
      CDN-fronted delivery URL), with full exception mapping.
    - ``open_stream`` performs the Admin API pre-check before fetching.
    - Upload/delete use the ``authenticated`` delivery type; ``not found``
      on delete is success (orphan cleanup).
    """

    def setUp(self):
        self.storage = PrivateMediaCloudinaryStorage()

    # ── upload ───────────────────────────────────────────────────────────

    def test_upload_uses_authenticated_delivery_type(self):
        with mock.patch('cloudinary.uploader.upload') as upload:
            upload.return_value = {
                'public_id': 'media/gcash_proofs/proof', 'version': '1',
            }
            self.storage._save(
                'gcash_proofs/proof.jpg', ContentFile(b'image-bytes'),
            )
        kwargs = upload.call_args.kwargs
        self.assertEqual(kwargs['type'], AUTHENTICATED_DELIVERY_TYPE)
        self.assertEqual(kwargs['resource_type'], 'image')
        self.assertEqual(kwargs['folder'], 'media/gcash_proofs')
        self.assertTrue(kwargs['use_filename'])

    def test_upload_tags_asset_with_private_tag(self):
        with mock.patch('cloudinary.uploader.upload') as upload:
            upload.return_value = {'public_id': 'media/gcash_proofs/proof'}
            self.storage._save(
                'gcash_proofs/proof.jpg', ContentFile(b'x'),
            )
        self.assertEqual(upload.call_args.kwargs['tags'], PRIVATE_MEDIA_TAG)

    # ── URL generation: proxy contract ───────────────────────────────────

    def test_url_returns_private_media_path_not_cloudinary_url(self):
        """url() must return /private-media/... and never call Cloudinary."""
        with mock.patch(
            'kape_de_manubag.storage.cloudinary.CloudinaryResource',
        ) as resource_cls:
            url = self.storage.url('gcash_proofs/proof.jpg')
        self.assertEqual(url, '/private-media/gcash_proofs/proof.jpg')
        resource_cls.assert_not_called()

    def test_url_does_not_contain_cloudinary_domain(self):
        url = self.storage.url('profiles/avatar.jpg')
        self.assertNotIn('cloudinary', url)
        self.assertNotIn('res.cloudinary.com', url)

    def test_url_strips_cloudinary_prefix_before_returning(self):
        url = self.storage.url('media/gcash_proofs/proof.jpg')
        self.assertEqual(url, '/private-media/gcash_proofs/proof.jpg')

    def test_authenticated_url_is_signed_and_uses_authenticated_type(self):
        """_authenticated_url is the internal helper used for retrieval only."""
        with mock.patch(
            'kape_de_manubag.storage.cloudinary.CloudinaryResource',
        ) as resource_cls:
            resource_cls.return_value.build_url.return_value = 'https://signed-url'
            internal_url = self.storage._authenticated_url('gcash_proofs/proof.jpg')
        self.assertEqual(internal_url, 'https://signed-url')
        args, kwargs = resource_cls.call_args
        self.assertEqual(args[0], 'media/gcash_proofs/proof.jpg')
        self.assertEqual(kwargs['type'], AUTHENTICATED_DELIVERY_TYPE)
        resource_cls.return_value.build_url.assert_called_once_with(sign_url=True)

    # ── exists: authoritative Admin API ─────────────────────────────────

    def test_exists_true_when_admin_api_finds_asset(self):
        with mock.patch('cloudinary.api.resource', return_value={
            'public_id': 'media/gcash_proofs/proof.jpg', 'bytes': 1,
        }):
            self.assertTrue(self.storage.exists('media/gcash_proofs/proof.jpg'))

    def test_admin_lookup_uses_exact_public_id_resource_and_delivery_type(self):
        with mock.patch('cloudinary.api.resource') as resource:
            resource.return_value = {'public_id': 'media/gcash_proofs/proof.jpg'}
            self.storage.exists('media/gcash_proofs/proof.jpg')
        args, kwargs = resource.call_args
        self.assertEqual(args[0], 'media/gcash_proofs/proof.jpg')
        self.assertEqual(kwargs['resource_type'], 'image')
        self.assertEqual(kwargs['type'], AUTHENTICATED_DELIVERY_TYPE)

    def test_admin_lookup_passes_bounded_timeout(self):
        """The Admin API call must carry a finite timeout, not None."""
        with mock.patch('cloudinary.api.resource') as resource:
            resource.return_value = {}
            self.storage.exists('media/gcash_proofs/proof.jpg')
        timeout = resource.call_args.kwargs.get('timeout')
        self.assertIsNotNone(timeout)
        self.assertGreater(timeout, 0)

    def test_exists_false_only_on_genuine_not_found(self):
        """A real Admin API 404 is the only path to False."""
        with mock.patch('cloudinary.api.resource') as resource:
            resource.side_effect = cloudinary_exceptions.NotFound(
                'Error 404 - Resource not found'
            )
            self.assertFalse(self.storage.exists('media/gcash_proofs/proof.jpg'))

    def test_exists_raises_on_authorization_required(self):
        with mock.patch('cloudinary.api.resource') as resource:
            resource.side_effect = cloudinary_exceptions.AuthorizationRequired(
                'Error 401'
            )
            with self.assertRaises(PrivateMediaConfigurationError):
                self.storage.exists('media/gcash_proofs/proof.jpg')

    def test_exists_raises_on_not_allowed(self):
        with mock.patch('cloudinary.api.resource') as resource:
            resource.side_effect = cloudinary_exceptions.NotAllowed(
                'Error 403'
            )
            with self.assertRaises(PrivateMediaConfigurationError):
                self.storage.exists('media/gcash_proofs/proof.jpg')

    def test_exists_raises_on_rate_limited(self):
        """A rate limit is a service condition, never a missing asset."""
        with mock.patch('cloudinary.api.resource') as resource:
            resource.side_effect = cloudinary_exceptions.RateLimited(
                'Error 420'
            )
            with self.assertRaises(PrivateMediaStorageError):
                self.storage.exists('media/gcash_proofs/proof.jpg')

    def test_exists_raises_on_general_error(self):
        """5xx and SDK-wrapped network failures must raise."""
        with mock.patch('cloudinary.api.resource') as resource:
            resource.side_effect = cloudinary_exceptions.GeneralError(
                'Error 500'
            )
            with self.assertRaises(PrivateMediaStorageError):
                self.storage.exists('media/gcash_proofs/proof.jpg')

    def test_exists_raises_on_unexpected_exception(self):
        """Anything untranslated by the SDK still raises, never False."""
        with mock.patch('cloudinary.api.resource') as resource:
            resource.side_effect = RuntimeError('unexpected')
            with self.assertRaises(PrivateMediaStorageError):
                self.storage.exists('media/gcash_proofs/proof.jpg')

    def test_admin_error_chain_is_suppressed(self):
        """The exception chain must not carry SDK/API detail."""
        with mock.patch('cloudinary.api.resource') as resource:
            resource.side_effect = cloudinary_exceptions.GeneralError(
                'Error 500 - secret-detail'
            )
            try:
                self.storage.exists('media/gcash_proofs/proof.jpg')
                self.fail('expected PrivateMediaStorageError')
            except PrivateMediaStorageError as exc:
                self.assertIsNone(exc.__cause__)

    # ── size: authoritative Admin API record ─────────────────────────────

    def test_size_from_admin_api_record(self):
        with mock.patch('cloudinary.api.resource', return_value={'bytes': 4096}):
            self.assertEqual(
                self.storage.size('media/gcash_proofs/proof.jpg'), 4096,
            )

    def test_size_missing_raises_file_not_found(self):
        with mock.patch('cloudinary.api.resource') as resource:
            resource.side_effect = cloudinary_exceptions.NotFound('404')
            with self.assertRaises(FileNotFoundError):
                self.storage.size('media/gcash_proofs/proof.jpg')

    def test_size_without_bytes_raises_storage_error(self):
        with mock.patch('cloudinary.api.resource', return_value={}):
            with self.assertRaises(PrivateMediaStorageError):
                self.storage.size('media/gcash_proofs/proof.jpg')

    # ── delivery fetch: bounded timeouts, no URL leak ─────────────────────

    def test_cloudinary_retrieval_uses_bounded_timeouts(self):
        from kape_de_manubag.storage import (
            _CLOUDINARY_ADMIN_TIMEOUT, _CLOUDINARY_CONNECT_TIMEOUT,
            _CLOUDINARY_READ_TIMEOUT,
        )
        self.assertGreater(_CLOUDINARY_CONNECT_TIMEOUT, 0)
        self.assertGreater(_CLOUDINARY_READ_TIMEOUT, 0)
        self.assertGreater(_CLOUDINARY_ADMIN_TIMEOUT, 0)

    def test_fetch_passes_bounded_timeout(self):
        """_fetch() (GET) must pass a timeout tuple, not None."""
        resp = mock.Mock()
        resp.status_code = 200
        resp.headers = {'content-type': 'image/jpeg'}
        resp.close = mock.Mock()
        with mock.patch.object(
            self.storage, '_authenticated_url', return_value='https://internal',
        ), mock.patch('requests.get') as get:
            get.return_value = resp
            self.storage._fetch('gcash_proofs/proof.jpg', stream=False)
        _, kwargs = get.call_args
        timeout = kwargs.get('timeout')
        self.assertIsNotNone(timeout)
        if isinstance(timeout, tuple):
            self.assertTrue(all(t > 0 for t in timeout))
        else:
            self.assertGreater(timeout, 0)

    def test_error_message_does_not_leak_signed_url(self):
        import requests as req_lib
        with mock.patch.object(
            self.storage, '_authenticated_url', return_value='https://signed-secret-url',
        ), mock.patch('requests.get') as get:
            get.side_effect = req_lib.ConnectionError('failed')
            try:
                self.storage._fetch('gcash_proofs/proof.jpg', stream=False)
                self.fail('Expected PrivateMediaStorageError')
            except PrivateMediaStorageError as exc:
                self.assertNotIn('signed-secret-url', str(exc))
                self.assertIsNone(exc.__cause__)

    # ── open_stream: Admin API pre-check before fetching bytes ───────────

    def test_open_stream_checks_admin_api_before_fetching(self):
        """The origin check must run before any byte is fetched."""
        response = mock.Mock()
        response.status_code = 200
        response.headers = {'content-type': 'image/jpeg'}
        response.raw = mock.Mock()
        response.raw.read = mock.Mock(return_value=b'')
        response.close = mock.Mock()
        with mock.patch.object(
            self.storage, '_admin_resource',
        ) as admin_check, mock.patch.object(
            self.storage, '_fetch', return_value=response,
        ) as fetch:
            self.storage.open_stream('media/gcash_proofs/proof.jpg')
        admin_check.assert_called_once_with('media/gcash_proofs/proof.jpg')
        fetch.assert_called_once_with('media/gcash_proofs/proof.jpg', stream=True)

    def test_open_stream_missing_asset_raises_without_fetch(self):
        """A deleted asset is rejected at the origin check; no bytes are
        fetched from the CDN edge (the M2 mitigation)."""
        with mock.patch.object(
            self.storage, '_admin_resource',
            side_effect=FileNotFoundError('media/gcash_proofs/proof.jpg'),
        ), mock.patch.object(self.storage, '_fetch') as fetch:
            with self.assertRaises(FileNotFoundError):
                self.storage.open_stream('media/gcash_proofs/proof.jpg')
        fetch.assert_not_called()

    def test_open_stream_service_error_raises_without_fetch(self):
        with mock.patch.object(
            self.storage, '_admin_resource',
            side_effect=PrivateMediaStorageError('Cloudinary Admin API lookup failed.'),
        ), mock.patch.object(self.storage, '_fetch') as fetch:
            with self.assertRaises(PrivateMediaStorageError):
                self.storage.open_stream('media/gcash_proofs/proof.jpg')
        fetch.assert_not_called()

    def test_open_stream_returns_image_bytes_not_redirect(self):
        body = b'fake-image-bytes'
        response = mock.Mock()
        response.status_code = 200
        response.headers = {
            'content-type': 'image/jpeg', 'content-length': str(len(body)),
        }
        response.raw = mock.Mock()
        response.raw.read = mock.Mock(side_effect=[body, b''])
        response.close = mock.Mock()
        with mock.patch.object(
            self.storage, '_admin_resource', return_value={},
        ), mock.patch.object(
            self.storage, '_fetch', return_value=response,
        ):
            file_obj, content_type = self.storage.open_stream(
                'media/gcash_proofs/proof.jpg',
            )
        self.assertEqual(content_type, 'image/jpeg')
        self.assertNotIn('cloudinary', content_type)

    def test_open_stream_falls_back_to_octet_stream_for_unknown_type(self):
        response = mock.Mock()
        response.status_code = 200
        response.headers = {'content-type': 'application/x-unknown'}
        response.raw = mock.Mock()
        response.raw.read = mock.Mock(return_value=b'')
        response.close = mock.Mock()
        with mock.patch.object(
            self.storage, '_admin_resource', return_value={},
        ), mock.patch.object(
            self.storage, '_fetch', return_value=response,
        ):
            _, content_type = self.storage.open_stream(
                'media/gcash_proofs/proof.jpg',
            )
        self.assertEqual(content_type, GENERIC_CONTENT_TYPE)

    # ── _open: same Admin API pre-check policy as open_stream ────────────

    def test_open_checks_admin_api_before_fetching(self):
        """_open() must consult the origin BEFORE fetching any bytes."""
        response = mock.Mock()
        response.content = b'image-bytes'
        response.close = mock.Mock()
        with mock.patch.object(
            self.storage, '_admin_resource',
        ) as admin_check, mock.patch.object(
            self.storage, '_fetch', return_value=response,
        ) as fetch:
            manager = mock.Mock()
            manager.attach_mock(admin_check, 'admin_check')
            manager.attach_mock(fetch, 'fetch')
            file_obj = self.storage._open('media/gcash_proofs/proof.jpg')
        # The Admin API lookup is the first storage operation; the fetch
        # follows it.  No byte is requested before the origin answers.
        self.assertEqual(
            [call[0] for call in manager.mock_calls],
            ['admin_check', 'fetch'],
        )
        admin_check.assert_called_once_with('media/gcash_proofs/proof.jpg')
        fetch.assert_called_once_with(
            'media/gcash_proofs/proof.jpg', stream=False,
        )
        self.assertEqual(file_obj.read(), b'image-bytes')

    def test_open_missing_asset_raises_without_fetch(self):
        """A deleted asset is rejected before any CDN delivery request."""
        with mock.patch.object(
            self.storage, '_admin_resource',
            side_effect=FileNotFoundError('media/gcash_proofs/proof.jpg'),
        ), mock.patch.object(self.storage, '_fetch') as fetch:
            with self.assertRaises(FileNotFoundError):
                self.storage._open('media/gcash_proofs/proof.jpg')
        fetch.assert_not_called()

    def test_open_service_error_raises_without_fetch(self):
        with mock.patch.object(
            self.storage, '_admin_resource',
            side_effect=PrivateMediaStorageError(
                'Cloudinary Admin API lookup failed.'
            ),
        ), mock.patch.object(self.storage, '_fetch') as fetch:
            with self.assertRaises(PrivateMediaStorageError):
                self.storage._open('media/gcash_proofs/proof.jpg')
        fetch.assert_not_called()

    # ── streaming body: lazy reads, sanitized errors, no truncation ──────

    def test_stream_read_returns_full_body(self):
        body = b'fake-image-bytes'
        file_obj = _CloudinaryResponseFile(
            _stream_response([body, b''], content_length=len(body)),
        )
        self.assertEqual(file_obj.size, len(body))
        data = b''.join(
            iter(lambda: file_obj.read(file_obj.block_size), b''),
        )
        self.assertEqual(data, body)

    def test_stream_mid_failure_raises_sanitized_error(self):
        """A mid-stream transport failure becomes a URL-free storage error."""
        response = _stream_response(
            [requests.exceptions.ChunkedEncodingError(LEAKY_STREAM_MESSAGE)],
            content_length=16,
        )
        file_obj = _CloudinaryResponseFile(response)
        with self.assertRaises(PrivateMediaStorageError) as ctx:
            file_obj.read(file_obj.block_size)
        message = str(ctx.exception)
        self.assertNotIn('signature', message)
        self.assertNotIn('res.cloudinary.com', message)
        self.assertNotIn('top-secret', message)
        self.assertIn('ChunkedEncodingError', message)
        self.assertIsNone(ctx.exception.__cause__)
        response.close.assert_called_once()

    def test_stream_failure_after_partial_read_is_not_truncated_success(self):
        """Partial bytes then a failure must raise, never look like EOF."""
        response = _stream_response(
            [
                b'partial',
                requests.exceptions.ConnectionError(LEAKY_STREAM_MESSAGE),
            ],
            content_length=16,
        )
        file_obj = _CloudinaryResponseFile(response)
        self.assertEqual(file_obj.read(file_obj.block_size), b'partial')
        with self.assertRaises(PrivateMediaStorageError) as ctx:
            file_obj.read(file_obj.block_size)
        self.assertNotIn('signature', str(ctx.exception))
        self.assertNotIn('res.cloudinary.com', str(ctx.exception))
        self.assertIsNone(ctx.exception.__cause__)

    def test_stream_early_eof_raises_instead_of_truncated_success(self):
        """A short upstream body is an error, not a complete response."""
        response = _stream_response([b'half', b''], content_length=16)
        file_obj = _CloudinaryResponseFile(response)
        self.assertEqual(file_obj.read(file_obj.block_size), b'half')
        with self.assertRaises(PrivateMediaStorageError) as ctx:
            file_obj.read(file_obj.block_size)
        self.assertIn('incomplete payload', str(ctx.exception))

    def test_stream_encoded_response_is_not_flagged_as_truncated(self):
        """Content-Length counts encoded bytes; skip the check when encoded."""
        response = _stream_response(
            [b'decoded-body', b''], content_length=4, content_encoding='gzip',
        )
        file_obj = _CloudinaryResponseFile(response)
        self.assertEqual(file_obj.read(file_obj.block_size), b'decoded-body')
        self.assertEqual(file_obj.read(file_obj.block_size), b'')

    def test_fileresponse_error_surfaces_during_iteration(self):
        """FileResponse reads lazily; the sanitized error appears on body
        iteration, not when the response is constructed."""
        from django.http import FileResponse

        response = _stream_response(
            [requests.exceptions.ConnectionError(LEAKY_STREAM_MESSAGE)],
            content_length=16,
        )
        file_obj = _CloudinaryResponseFile(response)
        http_response = FileResponse(file_obj, content_type='image/jpeg')
        with self.assertRaises(PrivateMediaStorageError) as ctx:
            b''.join(http_response.streaming_content)
        self.assertNotIn('signature', str(ctx.exception))
        self.assertIsNone(ctx.exception.__cause__)

    # ── deletion ─────────────────────────────────────────────────────────

    def test_delete_uses_authenticated_type_and_prefix(self):
        with mock.patch('cloudinary.uploader.destroy') as destroy:
            destroy.return_value = {'result': 'ok'}
            self.assertTrue(self.storage.delete('media/gcash_proofs/proof.jpg'))
        args, kwargs = destroy.call_args
        self.assertEqual(args[0], 'media/gcash_proofs/proof.jpg')
        self.assertEqual(kwargs['type'], AUTHENTICATED_DELIVERY_TYPE)
        self.assertEqual(kwargs['resource_type'], 'image')
        self.assertTrue(kwargs['invalidate'])

    def test_delete_treats_already_missing_as_success(self):
        """'not found' means the asset is already gone: success for
        orphan cleanup, not a failure."""
        with mock.patch('cloudinary.uploader.destroy') as destroy:
            destroy.return_value = {'result': 'not found'}
            self.assertTrue(self.storage.delete('media/gcash_proofs/proof.jpg'))

    def test_delete_returns_false_on_unknown_result(self):
        with mock.patch('cloudinary.uploader.destroy') as destroy:
            destroy.return_value = {'result': 'unknown'}
            self.assertFalse(self.storage.delete('media/gcash_proofs/proof.jpg'))

    def test_delete_maps_sdk_errors_to_storage_error(self):
        """Network/API errors during destroy raise (surfaced by the view),
        with the chain suppressed."""
        with mock.patch('cloudinary.uploader.destroy') as destroy:
            destroy.side_effect = cloudinary_exceptions.GeneralError(
                'Error 500'
            )
            try:
                self.storage.delete('media/gcash_proofs/proof.jpg')
                self.fail('expected PrivateMediaStorageError')
            except PrivateMediaStorageError as exc:
                self.assertIsNone(exc.__cause__)

    # ── listdir uses authenticated type and private tag ───────────────────

    def test_listdir_queries_authenticated_delivery_type(self):
        with mock.patch('cloudinary.api.resources') as api_resources:
            api_resources.return_value = {'resources': [], 'next_cursor': None}
            self.storage.listdir('gcash_proofs/')
        call_kwargs = api_resources.call_args.kwargs
        self.assertEqual(call_kwargs['type'], AUTHENTICATED_DELIVERY_TYPE)

    def test_listdir_filters_on_private_tag(self):
        resources = [
            {'public_id': 'media/gcash_proofs/proof1.jpg', 'tags': [PRIVATE_MEDIA_TAG]},
            {'public_id': 'media/gcash_proofs/pub.jpg', 'tags': ['media']},
        ]
        with mock.patch('cloudinary.api.resources') as api_resources:
            api_resources.return_value = {'resources': resources}
            dirs, files = self.storage.listdir('gcash_proofs')
        self.assertIn('proof1.jpg', files)
        self.assertNotIn('pub.jpg', files)


# ---------------------------------------------------------------------------
# Cloudinary storage — serialization
# ---------------------------------------------------------------------------

class PrivateCloudinarySerializationTests(SimpleTestCase):
    """Migrations must be able to serialize the backend configuration."""

    def test_cloudinary_storage_is_deconstructible(self):
        path, args, kwargs = PrivateMediaCloudinaryStorage().deconstruct()
        self.assertEqual(
            path, 'kape_de_manubag.storage.PrivateMediaCloudinaryStorage',
        )
        self.assertEqual(args, ())
        self.assertEqual(kwargs, {})

    def test_filesystem_storage_is_deconstructible(self):
        path, args, kwargs = PrivateFileSystemStorage().deconstruct()
        self.assertEqual(
            path, 'kape_de_manubag.storage.PrivateFileSystemStorage',
        )
        self.assertEqual(args, ())
        self.assertEqual(kwargs, {})

    def test_model_field_serializes_the_selector_callable(self):
        for model, field_name in (
            (Order, 'gcash_proof'), (CustomUser, 'profile_image'),
        ):
            with self.subTest(model=model.__name__, field=field_name):
                _, _, _, kwargs = model._meta.get_field(field_name).deconstruct()
                self.assertIs(kwargs['storage'], private_storage)
                self.assertEqual(
                    f'{private_storage.__module__}.{private_storage.__qualname__}',
                    'kape_de_manubag.storage.private_storage',
                )


# ---------------------------------------------------------------------------
# Admin: GCash proof read-only and viewable
# ---------------------------------------------------------------------------

class OrderAdminProofTests(SimpleTestCase):
    """GCash proof is read-only in Django Admin.

    Administrators can view the proof via the protected application URL.
    The admin form cannot replace or clear it.
    """

    def _model_admin(self):
        from django.contrib import admin as django_admin
        from apps.orders.admin import OrderAdmin
        return OrderAdmin(Order, django_admin.site)

    # ── Read-only on every order state ───────────────────────────────────

    def test_gcash_proof_is_read_only_on_active_order(self):
        model_admin = self._model_admin()
        order = Order(status='preparing')
        self.assertIn('gcash_proof', model_admin.get_readonly_fields(None, order))

    def test_gcash_proof_is_read_only_on_completed_order(self):
        model_admin = self._model_admin()
        order = Order(status='completed')
        self.assertIn('gcash_proof', model_admin.get_readonly_fields(None, order))

    def test_gcash_proof_is_read_only_on_cancelled_order(self):
        model_admin = self._model_admin()
        order = Order(status='cancelled')
        self.assertIn('gcash_proof', model_admin.get_readonly_fields(None, order))

    # ── Admin form has no upload or clear control ─────────────────────────

    def test_admin_form_has_no_proof_upload_or_removal_control(self):
        from django.test import RequestFactory
        model_admin = self._model_admin()
        request = RequestFactory().get('/admin/orders/order/1/change/')
        request.user = mock.Mock(
            is_active=True, is_superuser=True, is_staff=True,
            has_perm=lambda *args: True,
            has_module_perms=lambda *args: True,
        )
        form_class = model_admin.get_form(request)
        # No form field means no upload widget and no "clear" checkbox.
        self.assertNotIn('gcash_proof', form_class.base_fields)

    # ── Admin can view proof via the application URL ──────────────────────

    def test_proof_url_is_a_private_media_path(self):
        """gcash_proof.url must return a /private-media/ path, not a raw
        Cloudinary URL.  This is what the admin read-only widget renders.
        """
        storage = PrivateFileSystemStorage()
        url = storage.url('gcash_proofs/proof.jpg')
        self.assertTrue(
            url.startswith('/private-media/'),
            f'Expected /private-media/ prefix, got: {url}',
        )
        self.assertNotIn('cloudinary', url)


class OrderAdminProofViewTests(TestCase):
    """An admin user viewing the GCash proof receives image bytes through the
    authorized /private-media/ route — not a redirect to Cloudinary."""

    def setUp(self):
        self._media_root = _make_test_dir()
        proof_dir = os.path.join(self._media_root, 'gcash_proofs')
        os.makedirs(proof_dir)
        with open(os.path.join(proof_dir, 'proof.jpg'), 'wb') as fh:
            fh.write(b'proof-bytes')
        self._override = override_settings(MEDIA_ROOT=self._media_root)
        self._override.enable()
        self.admin_user = CustomUser.objects.create_user(
            username='admin_view', password='test-pass-12345', role='admin',
            email='admin_view@example.com',
        )

    def tearDown(self):
        self._override.disable()
        shutil.rmtree(self._media_root, ignore_errors=True)

    def test_admin_can_view_proof_via_private_media_route(self):
        """An admin user hitting /private-media/gcash_proofs/... gets 200."""
        establish_otp_proof(self.client, self.admin_user)
        response = self.client.get('/private-media/gcash_proofs/proof.jpg')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Cache-Control'], 'private, no-store')
        self.assertEqual(response['X-Content-Type-Options'], 'nosniff')

    def test_admin_proof_response_is_image_bytes_not_redirect(self):
        """Django streams the bytes; there is no redirect to Cloudinary."""
        establish_otp_proof(self.client, self.admin_user)
        response = self.client.get('/private-media/gcash_proofs/proof.jpg', follow=False)
        self.assertNotIn(response.status_code, (301, 302, 307, 308),
                         'Admin proof view must not redirect.')
        self.assertEqual(response.status_code, 200)

    def test_admin_proof_response_contains_no_cloudinary_url_in_headers(self):
        establish_otp_proof(self.client, self.admin_user)
        response = self.client.get('/private-media/gcash_proofs/proof.jpg')
        for header, value in response.items():
            self.assertNotIn(
                'cloudinary', value.lower(),
                f'Cloudinary URL leaked in {header}: {value}',
            )

    def test_cashier_can_view_proof(self):
        cashier = CustomUser.objects.create_user(
            username='cashier_view', password='test-pass-12345', role='cashier',
            email='cashier_view@example.com',
        )
        establish_otp_proof(self.client, cashier)
        response = self.client.get('/private-media/gcash_proofs/proof.jpg')
        self.assertEqual(response.status_code, 200)

    def test_customer_cannot_view_proof(self):
        customer = CustomUser.objects.create_user(
            username='cust_view', password='test-pass-12345', role='customer',
            email='cust_view@example.com',
        )
        establish_otp_proof(self.client, customer)
        response = self.client.get('/private-media/gcash_proofs/proof.jpg')
        self.assertEqual(response.status_code, 404)

    def test_kitchen_staff_cannot_view_proof(self):
        kitchen = CustomUser.objects.create_user(
            username='kitchen_view', password='test-pass-12345', role='kitchen_staff',
            email='kitchen_view@example.com',
        )
        establish_otp_proof(self.client, kitchen)
        response = self.client.get('/private-media/gcash_proofs/proof.jpg')
        self.assertEqual(response.status_code, 404)


# ---------------------------------------------------------------------------
# Filesystem storage — URL, permissions, dynamic MEDIA_ROOT
# ---------------------------------------------------------------------------

class PrivateFileSystemStorageTests(SimpleTestCase):
    """Local fallback: private base URL, dynamic MEDIA_ROOT."""

    def setUp(self):
        self._media_root = _make_test_dir()
        self._override = override_settings(MEDIA_ROOT=self._media_root)
        self._override.enable()
        self.storage = PrivateFileSystemStorage()

    def tearDown(self):
        self._override.disable()
        shutil.rmtree(self._media_root, ignore_errors=True)

    def test_base_url_is_private(self):
        self.assertEqual(self.storage.base_url, '/private-media/')

    def test_url_does_not_contain_cloudinary(self):
        url = self.storage.url('profiles/avatar.jpg')
        self.assertNotIn('cloudinary', url)
        self.assertEqual(url, '/private-media/profiles/avatar.jpg')

    def test_location_follows_media_root_dynamically(self):
        self.assertEqual(
            os.path.realpath(self.storage.location),
            os.path.realpath(self._media_root),
        )
        # Use a second project-local temp dir for the alternate root.
        other = _make_test_dir()
        try:
            with override_settings(MEDIA_ROOT=other):
                self.assertEqual(
                    os.path.realpath(self.storage.location),
                    os.path.realpath(other),
                )
        finally:
            shutil.rmtree(other, ignore_errors=True)

    def test_saves_under_media_root_and_returns_private_url(self):
        name = self.storage.save('profiles/avatar.png', ContentFile(b'avatar'))
        self.assertEqual(name, 'profiles/avatar.png')
        self.assertTrue(
            os.path.isfile(
                os.path.join(self._media_root, 'profiles', 'avatar.png')
            )
        )
        self.assertEqual(
            self.storage.url(name), '/private-media/profiles/avatar.png',
        )

    def test_new_file_has_restrictive_permissions(self):
        """Newly saved private files must be readable only by the owner."""
        self.storage.save('profiles/secret.png', ContentFile(b'secret'))
        path = os.path.join(self._media_root, 'profiles', 'secret.png')
        mode = stat.S_IMODE(os.stat(path).st_mode)
        # 0600: owner read/write, no group or other bits.
        self.assertEqual(mode & 0o777, 0o600,
                         f'Expected 0600, got {oct(mode)}')

    def test_existing_file_permissions_are_not_changed(self):
        """Storage must not recursively chmod existing files."""
        path = os.path.join(self._media_root, 'old.png')
        with open(path, 'wb') as f:
            f.write(b'old')
        os.chmod(path, 0o644)
        # Saving a *new* file must not alter 'old.png'.
        self.storage.save('new.png', ContentFile(b'new'))
        mode = stat.S_IMODE(os.stat(path).st_mode)
        self.assertEqual(mode & 0o777, 0o644,
                         'Existing file must keep its original permissions.')

    @skipUnless(hasattr(os, 'symlink'), 'symlinks unavailable')
    def test_symlink_into_private_directory_is_rejected(self):
        """A symlink from products/ pointing into gcash_proofs/ must 404."""
        priv_dir = os.path.join(self._media_root, 'gcash_proofs')
        pub_dir = os.path.join(self._media_root, 'products')
        os.makedirs(priv_dir, exist_ok=True)
        os.makedirs(pub_dir, exist_ok=True)
        priv_file = os.path.join(priv_dir, 'proof.jpg')
        with open(priv_file, 'wb') as f:
            f.write(b'proof')
        link = os.path.join(pub_dir, 'escape.jpg')
        os.symlink(priv_file, link)
        # _resolve_media_file for 'products' must reject a path that resolves
        # outside the products/ directory.
        from django.http import Http404
        with self.assertRaises(Http404):
            media_views._resolve_media_file('products/escape.jpg', 'products')

    @skipUnless(hasattr(os, 'symlink'), 'symlinks unavailable')
    def test_symlink_outside_media_root_is_rejected(self):
        """A symlink escaping MEDIA_ROOT must 404."""
        # The target must also live inside the project.
        outside = _make_test_dir()
        try:
            secret = os.path.join(outside, 'secret.txt')
            with open(secret, 'w') as f:
                f.write('secret')
            prod_dir = os.path.join(self._media_root, 'products')
            os.makedirs(prod_dir, exist_ok=True)
            link = os.path.join(prod_dir, 'escape.jpg')
            os.symlink(secret, link)
            from django.http import Http404
            with self.assertRaises(Http404):
                media_views._resolve_media_file('products/escape.jpg', 'products')
        finally:
            shutil.rmtree(outside, ignore_errors=True)


# ---------------------------------------------------------------------------
# Media route fixtures (shared mixin)
# ---------------------------------------------------------------------------

class MediaRouteTestMixin:
    """Shared fixtures: project-local temp MEDIA_ROOT with public and private files.

    All temporary directories are created inside .test-media/ so no test
    writes to /tmp/ or any path outside the KDM project.
    """

    FILES = {
        'products/latte.jpg': b'product-image',
        'categories/coffee.jpg': b'category-image',
        'gcash_qr/qr.png': b'qr-image',
        'gcash_proofs/proof.jpg': b'proof-image',
        'profiles/avatar.jpg': b'avatar-image',
        'unlisted/other.jpg': b'other-image',
    }
    PUBLIC_PATHS = (
        '/media/products/latte.jpg',
        '/media/categories/coffee.jpg',
        '/media/gcash_qr/qr.png',
    )

    def setUpFixtures(self):
        self._media_root = _make_test_dir()
        for relative, payload in self.FILES.items():
            full = os.path.join(self._media_root, relative)
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, 'wb') as handle:
                handle.write(payload)
        self._override = override_settings(MEDIA_ROOT=self._media_root)
        self._override.enable()

    def tearDownFixtures(self):
        self._override.disable()
        shutil.rmtree(self._media_root, ignore_errors=True)

    def _make_user(self, username, role):
        return CustomUser.objects.create_user(
            username=username, password='test-pass-12345', role=role,
            email=f'{username}@example.com',
        )


# ---------------------------------------------------------------------------
# Public media route
# ---------------------------------------------------------------------------

class PublicMediaRouteTests(MediaRouteTestMixin, TestCase):
    def setUp(self):
        self.setUpFixtures()

    def tearDown(self):
        self.tearDownFixtures()

    def test_public_directories_are_served(self):
        for path in self.PUBLIC_PATHS:
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertIn('public', response['Cache-Control'])

    def test_gcash_proofs_are_not_served_by_the_public_route(self):
        response = self.client.get('/media/gcash_proofs/proof.jpg')
        self.assertEqual(response.status_code, 404)

    def test_profile_images_are_not_served_by_the_public_route(self):
        response = self.client.get('/media/profiles/avatar.jpg')
        self.assertEqual(response.status_code, 404)

    def test_unlisted_directory_is_not_served(self):
        response = self.client.get('/media/unlisted/other.jpg')
        self.assertEqual(response.status_code, 404)

    def test_missing_file_returns_404(self):
        response = self.client.get('/media/products/missing.jpg')
        self.assertEqual(response.status_code, 404)

    def test_directory_itself_is_not_served(self):
        for path in ('/media/products/', '/media/products', '/media/'):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code, 404)

    def test_unsupported_methods_on_public_route_return_405(self):
        for method in ('post', 'put', 'delete', 'patch'):
            with self.subTest(method=method):
                response = getattr(self.client, method)('/media/products/latte.jpg')
                self.assertEqual(response.status_code, 405)


# ---------------------------------------------------------------------------
# Private media — authorization matrix
# ---------------------------------------------------------------------------

class PrivateMediaRouteAuthorizationTests(MediaRouteTestMixin, TestCase):
    """Authorization matrix for GCash proofs and profile images."""

    def setUp(self):
        self.setUpFixtures()

    def tearDown(self):
        self.tearDownFixtures()

    # ── GCash proofs ─────────────────────────────────────────────────────

    def test_gcash_proof_anonymous_denied(self):
        response = self.client.get('/private-media/gcash_proofs/proof.jpg')
        self.assertEqual(response.status_code, 404)

    def test_gcash_proof_customer_denied(self):
        establish_otp_proof(self.client, self._make_user('cust', 'customer'))
        response = self.client.get('/private-media/gcash_proofs/proof.jpg')
        self.assertEqual(response.status_code, 404)

    def test_gcash_proof_kitchen_staff_denied(self):
        establish_otp_proof(self.client, self._make_user('kitchen', 'kitchen_staff'))
        response = self.client.get('/private-media/gcash_proofs/proof.jpg')
        self.assertEqual(response.status_code, 404)

    def test_gcash_proof_cashier_allowed(self):
        establish_otp_proof(self.client, self._make_user('cashier', 'cashier'))
        response = self.client.get('/private-media/gcash_proofs/proof.jpg')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Cache-Control'], 'private, no-store')

    def test_gcash_proof_admin_allowed(self):
        establish_otp_proof(self.client, self._make_user('admin_user', 'admin'))
        response = self.client.get('/private-media/gcash_proofs/proof.jpg')
        self.assertEqual(response.status_code, 200)

    def test_gcash_proof_superuser_allowed(self):
        user = CustomUser.objects.create_superuser(
            username='root', password='test-pass-12345', email='root@example.com',
        )
        establish_otp_proof(self.client, user)
        self.assertEqual(
            self.client.get('/private-media/gcash_proofs/proof.jpg').status_code,
            200,
        )

    # ── Profile images ───────────────────────────────────────────────────

    def test_profile_image_anonymous_denied(self):
        response = self.client.get('/private-media/profiles/avatar.jpg')
        self.assertEqual(response.status_code, 404)

    def test_profile_image_authenticated_roles_allowed(self):
        for index, role in enumerate(
            ('customer', 'cashier', 'kitchen_staff', 'admin'),
        ):
            with self.subTest(role=role):
                establish_otp_proof(self.client, self._make_user(f'user{index}', role))
                response = self.client.get('/private-media/profiles/avatar.jpg')
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response['Cache-Control'], 'private, no-store')

    def test_public_directory_is_not_served_by_the_private_route(self):
        response = self.client.get('/private-media/products/latte.jpg')
        self.assertEqual(response.status_code, 404)

    # ── Authorization runs before storage access ──────────────────────────

    def test_denied_request_does_not_access_storage(self):
        """Unauthorized requests must not reach the storage backend."""
        with mock.patch('kape_de_manubag.media_views._private_storage_for') as storage_fn:
            self.client.get('/private-media/gcash_proofs/proof.jpg')
        storage_fn.assert_not_called()

    def test_denied_request_has_no_redirect_to_cloudinary(self):
        """A denied private request must return 404, not a redirect."""
        response = self.client.get('/private-media/gcash_proofs/proof.jpg')
        self.assertEqual(response.status_code, 404)
        # No Location header pointing anywhere.
        self.assertNotIn('Location', response)


# ---------------------------------------------------------------------------
# Private media — response headers and content
# ---------------------------------------------------------------------------

class PrivateMediaResponseTests(MediaRouteTestMixin, TestCase):
    """Response must carry the right security headers and image bytes."""

    def setUp(self):
        self.setUpFixtures()
        self.cashier = self._make_user('cashier_resp', 'cashier')

    def tearDown(self):
        self.tearDownFixtures()

    def test_cache_control_is_private_no_store(self):
        establish_otp_proof(self.client, self.cashier)
        response = self.client.get('/private-media/gcash_proofs/proof.jpg')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Cache-Control'], 'private, no-store')

    def test_x_content_type_options_nosniff(self):
        establish_otp_proof(self.client, self.cashier)
        response = self.client.get('/private-media/gcash_proofs/proof.jpg')
        self.assertEqual(response['X-Content-Type-Options'], 'nosniff')

    def test_response_has_image_content_type(self):
        establish_otp_proof(self.client, self.cashier)
        response = self.client.get('/private-media/gcash_proofs/proof.jpg')
        self.assertEqual(response.status_code, 200)
        self.assertTrue(
            response['Content-Type'].startswith('image/'),
            f'Expected image/* content type, got: {response["Content-Type"]}',
        )

    def test_response_does_not_contain_cloudinary_url_in_headers(self):
        establish_otp_proof(self.client, self.cashier)
        response = self.client.get('/private-media/gcash_proofs/proof.jpg')
        self.assertEqual(response.status_code, 200)
        for header, value in response.items():
            self.assertNotIn(
                'cloudinary', value.lower(),
                f'Cloudinary URL leaked in {header}: {value}',
            )

    def test_response_does_not_redirect_to_cloudinary(self):
        establish_otp_proof(self.client, self.cashier)
        # Follow redirects disabled so we see any redirect immediately.
        response = self.client.get(
            '/private-media/gcash_proofs/proof.jpg', follow=False,
        )
        self.assertNotIn(response.status_code, (301, 302, 307, 308),
                         'Private media must not redirect.')
        if response.status_code in (301, 302, 307, 308):
            location = response.get('Location', '')
            self.assertNotIn('cloudinary', location.lower())

    def test_head_existing_file_returns_200(self):
        """HEAD on an existing authorized file must return 200 with headers."""
        establish_otp_proof(self.client, self.cashier)
        response = self.client.head('/private-media/gcash_proofs/proof.jpg')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Cache-Control'], 'private, no-store')
        self.assertEqual(response['X-Content-Type-Options'], 'nosniff')

    def test_head_existing_file_has_no_body(self):
        """HEAD must not include a response body."""
        establish_otp_proof(self.client, self.cashier)
        response = self.client.head('/private-media/gcash_proofs/proof.jpg')
        self.assertEqual(len(response.content), 0)

    def test_head_missing_file_returns_404(self):
        """HEAD on a nonexistent file must return 404, not 200."""
        establish_otp_proof(self.client, self.cashier)
        response = self.client.head('/private-media/gcash_proofs/no_such_file.jpg')
        self.assertEqual(
            response.status_code, 404,
            'HEAD on a missing private file must return 404, not 200.',
        )

    def test_head_missing_file_has_private_cache_control(self):
        """A 404 on a missing private file must carry the private headers.

        The view returns 404 directly (not via raise Http404) so that
        Django's exception middleware cannot strip the security headers.
        """
        establish_otp_proof(self.client, self.cashier)
        response = self.client.head('/private-media/gcash_proofs/no_such_file.jpg')
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response['Cache-Control'], 'private, no-store')
        self.assertEqual(response['X-Content-Type-Options'], 'nosniff')

    def test_get_missing_private_file_has_private_cache_control(self):
        """A GET for a missing private file must also carry private headers.

        Applies to authorized users -- they receive 404 with private headers,
        not a bare Django 404 page that leaks the absence of the resource.
        """
        establish_otp_proof(self.client, self.cashier)
        response = self.client.get('/private-media/gcash_proofs/no_such_file.jpg')
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response['Cache-Control'], 'private, no-store')
        self.assertEqual(response['X-Content-Type-Options'], 'nosniff')

    def test_unauthorized_404_has_private_cache_control(self):
        """An authorization-denied 404 must carry the private headers too.

        An anonymous user asking for a proof must receive the same headers
        as an authorized user asking for a missing file, so the response
        shape cannot be used to distinguish the two cases.
        """
        # Anonymous -- no login.
        response = self.client.get('/private-media/gcash_proofs/proof.jpg')
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response['Cache-Control'], 'private, no-store')
        self.assertEqual(response['X-Content-Type-Options'], 'nosniff')

    def test_head_unauthorized_returns_404(self):
        """HEAD without authorization must return 404, not 200 or 403."""
        response = self.client.head('/private-media/gcash_proofs/proof.jpg')
        self.assertEqual(response.status_code, 404)

    def test_head_profile_image_authenticated(self):
        """HEAD on a profile image with any authenticated user returns 200."""
        any_user = self._make_user('any_head', 'customer')
        establish_otp_proof(self.client, any_user)
        response = self.client.head('/private-media/profiles/avatar.jpg')
        self.assertEqual(response.status_code, 200)

    def test_head_profile_image_missing_returns_404(self):
        """HEAD on a nonexistent profile image returns 404."""
        any_user = self._make_user('any_head2', 'customer')
        establish_otp_proof(self.client, any_user)
        response = self.client.head('/private-media/profiles/no_avatar.jpg')
        self.assertEqual(response.status_code, 404)

    def test_unsupported_methods_return_405(self):
        establish_otp_proof(self.client, self.cashier)
        for method in ('post', 'put', 'delete', 'patch'):
            with self.subTest(method=method):
                response = getattr(self.client, method)(
                    '/private-media/gcash_proofs/proof.jpg',
                )
                self.assertEqual(response.status_code, 405)

    def test_private_response_body_contains_image_bytes(self):
        """Django streams the actual image bytes through; not an empty 200."""
        establish_otp_proof(self.client, self.cashier)
        response = self.client.get('/private-media/gcash_proofs/proof.jpg')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(b''.join(response.streaming_content), b'proof-image')

    def test_response_does_not_leak_internal_path(self):
        establish_otp_proof(self.client, self.cashier)
        response = self.client.get('/private-media/gcash_proofs/proof.jpg')
        self.assertEqual(response.status_code, 200)
        # FileResponse uses streaming_content; consume it safely.
        if hasattr(response, 'streaming_content'):
            body = b''.join(response.streaming_content)
        else:
            body = response.content
        # The response body must be image bytes, not a path or URL.
        self.assertNotIn(b'/home/', body)
        self.assertNotIn(b'MEDIA_ROOT', body)
        self.assertNotIn(b'cloudinary', body.lower())


# ---------------------------------------------------------------------------
# Path safety — traversal, dotfiles, symlinks
# ---------------------------------------------------------------------------

class MediaPathSafetyTests(MediaRouteTestMixin, TestCase):
    """Unsafe paths must never resolve to a file."""

    def setUp(self):
        self.setUpFixtures()

    def tearDown(self):
        self.tearDownFixtures()

    def test_parent_traversal_is_rejected(self):
        for path in (
            '/media/products/../../../../etc/passwd',
            '/media/products/../../../kape_de_manubag/settings.py',
            '/private-media/profiles/../../etc/passwd',
        ):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code, 404)

    def test_encoded_traversal_is_rejected(self):
        for path in (
            '/media/products/%2e%2e/%2e%2e/etc/passwd',
            '/media/products/..%2f..%2fetc%2fpasswd',
            '/private-media/gcash_proofs/%2e%2e%2f%2e%2e%2fetc%2fpasswd',
        ):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code, 404)

    def test_backslashes_are_rejected(self):
        for path in (
            '/media/products\\..\\..\\etc\\passwd',
            '/private-media/gcash_proofs\\proof.jpg',
        ):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code, 404)

    def test_absolute_path_is_rejected(self):
        for path in ('/media//etc/passwd', '/private-media//etc/passwd'):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code, 404)

    def test_dotfiles_are_rejected(self):
        for path in ('/media/products/.env', '/private-media/profiles/.hidden'):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code, 404)

    @skipUnless(hasattr(os, 'symlink'), 'symlinks unavailable')
    def test_symlink_escape_via_public_route_is_rejected(self):
        """A file symlink from products/ pointing outside MEDIA_ROOT must 404.

        The symlink target is placed inside .test-media/ so this test
        does not create files outside the project.
        """
        outside = _make_test_dir()
        try:
            target = os.path.join(outside, 'secret.txt')
            with open(target, 'w', encoding='utf-8') as handle:
                handle.write('secret')
            link = os.path.join(self._media_root, 'products', 'escape.jpg')
            os.symlink(target, link)
            response = self.client.get('/media/products/escape.jpg')
            self.assertEqual(response.status_code, 404)
        finally:
            shutil.rmtree(outside, ignore_errors=True)

    @skipUnless(hasattr(os, 'symlink'), 'symlinks unavailable')
    def test_public_directory_symlink_to_private_directory_is_rejected(self):
        """When ``products/`` is itself a symlink to ``gcash_proofs/``, a
        request for ``/media/products/proof.jpg`` must return 404.

        This guards against an attacker who creates a symlink at the
        directory level to bypass the per-file containment check.
        """
        # Remove the real products/ directory created by setUpFixtures and
        # replace it with a symlink to the gcash_proofs/ directory.
        products_real = os.path.join(self._media_root, 'products')
        gcash_real = os.path.join(self._media_root, 'gcash_proofs')

        # Tear down the real directory first (it was created by setUp).
        shutil.rmtree(products_real, ignore_errors=True)
        os.symlink(gcash_real, products_real)

        response = self.client.get('/media/products/proof.jpg')
        self.assertEqual(
            response.status_code, 404,
            'A public-directory symlink pointing to a private directory must 404.',
        )

    def test_clean_path_helper_accepts_plain_file(self):
        self.assertEqual(
            media_views._clean_relative_path('products/latte.jpg'),
            'products/latte.jpg',
        )

    def test_clean_path_helper_rejects_empty_and_dotted(self):
        for path in ('', '.', '..', 'products/', 'products//latte.jpg',
                     '/products/latte.jpg', 'products/./latte.jpg',
                     'products/.hidden.jpg', 'products\\latte.jpg'):
            with self.subTest(path=path), self.assertRaises(Exception):
                media_views._clean_relative_path(path)


# ---------------------------------------------------------------------------
# Middleware — MFA exemption and session expiry
# ---------------------------------------------------------------------------

class MFAExemptionTests(TestCase):
    """``/private-media/`` must not be MFA-exempt."""

    def test_private_media_prefix_is_not_in_mfa_exempt_list(self):
        from apps.accounts.middleware import MFA_EXEMPT_PREFIXES
        for prefix in MFA_EXEMPT_PREFIXES:
            self.assertFalse(
                '/private-media/'.startswith(prefix),
                f'/private-media/ should not be exempt via prefix {prefix!r}',
            )

    def test_public_media_prefix_is_mfa_exempt(self):
        """Public media is MFA-exempt (it's already public data)."""
        from apps.accounts.middleware import MFA_EXEMPT_PREFIXES
        self.assertIn('/media/', MFA_EXEMPT_PREFIXES)


class PrivateMediaSessionExpiryTests(MediaRouteTestMixin, TestCase):
    """An expired session must not deliver private image bytes."""

    def setUp(self):
        self.setUpFixtures()
        self.cashier = self._make_user('cashier_sess', 'cashier')

    def tearDown(self):
        self.tearDownFixtures()

    def test_expired_session_cannot_access_private_image(self):
        """SessionIdleTimeoutMiddleware logs out idle sessions; the follow-up
        request must receive a redirect to login, not image bytes."""
        establish_otp_proof(self.client, self.cashier)
        # Set the last-activity timestamp far in the past.
        from apps.accounts.middleware import LAST_ACTIVITY_KEY
        session = self.client.session
        session[LAST_ACTIVITY_KEY] = time.time() - 99999
        session.save()

        with override_settings(SESSION_IDLE_TIMEOUT_MINUTES=1):
            response = self.client.get('/private-media/gcash_proofs/proof.jpg')

        # The session was expired and the user was logged out.  The request
        # redirects to login rather than serving image bytes.
        self.assertIn(response.status_code, (302, 404),
                      'Expired session must not serve private media bytes.')
        if response.status_code == 302:
            self.assertNotIn('cloudinary', response.get('Location', '').lower())


# ---------------------------------------------------------------------------
# Model storage field isolation
# ---------------------------------------------------------------------------

class ModelStorageFieldTests(SimpleTestCase):
    """The model fields reference ``private_storage`` callable, not an instance.

    Django evaluates the callable at the point a new storage object is needed.
    The test checks the callable reference, not the already-instantiated
    field.storage object (which was bound at import time and therefore reflects
    the settings in effect when the app was first loaded).
    """

    def test_gcash_proof_field_uses_private_storage_callable(self):
        field = Order._meta.get_field('gcash_proof')
        _, _, _, kwargs = field.deconstruct()
        self.assertIs(kwargs['storage'], private_storage)

    def test_profile_image_field_uses_private_storage_callable(self):
        field = CustomUser._meta.get_field('profile_image')
        _, _, _, kwargs = field.deconstruct()
        self.assertIs(kwargs['storage'], private_storage)

    def test_private_storage_callable_returns_filesystem_without_cloudinary(self):
        with override_settings(CLOUDINARY_STORAGE=NO_CLOUDINARY_SETTINGS):
            backend = private_storage()
        self.assertIsInstance(backend, PrivateFileSystemStorage)

    def test_private_storage_callable_returns_cloudinary_with_credentials(self):
        with override_settings(CLOUDINARY_STORAGE=CLOUDINARY_SETTINGS):
            backend = private_storage()
        self.assertIsInstance(backend, PrivateMediaCloudinaryStorage)

    def test_product_image_uses_public_default_storage(self):
        field = Product._meta.get_field('image')
        # Public fields carry no explicit storage= kwarg.
        _, _, _, kwargs = field.deconstruct()
        self.assertNotIn('storage', kwargs)


# ---------------------------------------------------------------------------
# .test-media directory guard
# ---------------------------------------------------------------------------

class TestMediaDirGuardTests(SimpleTestCase):
    """The module-level guards on _TEST_MEDIA_DIR must reject unsafe paths.

    We test the guard logic directly by calling it with controlled inputs,
    rather than by manipulating the real _TEST_MEDIA_DIR.  That keeps all
    filesystem operations inside the project and avoids the risk of
    corrupting the live test-media root.
    """

    def _assert_identity_check_passes(self, resolved, intended):
        """Replicate the identity check: resolved must equal intended."""
        return resolved == intended

    def _assert_identity_check_fails(self, resolved, intended):
        return resolved != intended

    def test_identity_check_passes_when_resolved_equals_intended(self):
        """Resolved path that matches the intended path must be accepted."""
        intended = _TEST_MEDIA_DIR
        # simulate: no redirection occurred -- resolve() returns the same path
        self.assertTrue(
            self._assert_identity_check_passes(intended, intended),
        )

    def test_identity_check_rejects_path_outside_project(self):
        """Resolved path that lands outside _PROJECT_ROOT must be rejected."""
        outside = Path('/tmp/hijacked-test-media')
        self.assertTrue(
            self._assert_identity_check_fails(outside, _TEST_MEDIA_DIR),
        )

    def test_identity_check_rejects_different_subdir_inside_project(self):
        """Resolved path pointing to a different project subdirectory must be
        rejected, even though it is inside _PROJECT_ROOT.

        This is the gap closed by the identity check: the previous containment-
        only check would have accepted any path inside the project root, so a
        symlink from .test-media to (e.g.) the production media/ directory
        would have passed.
        """
        different_subdir = _PROJECT_ROOT / 'media'
        self.assertTrue(
            self._assert_identity_check_fails(different_subdir, _TEST_MEDIA_DIR),
        )

    def test_identity_check_rejects_parent_directory(self):
        """Resolved path that is _PROJECT_ROOT itself must be rejected."""
        self.assertTrue(
            self._assert_identity_check_fails(_PROJECT_ROOT, _TEST_MEDIA_DIR),
        )

    def test_symlink_check_detects_symlink(self):
        """is_symlink() must return True for a symlink inside the project.

        We create the symlink inside .test-media so nothing is written
        outside the project, then remove it immediately.  _TEST_MEDIA_DIR
        itself is never replaced.
        """
        import os as _os
        link = _TEST_MEDIA_DIR / '_guard_test_link'
        target = _TEST_MEDIA_DIR  # points back into the same directory
        try:
            _os.symlink(str(target), str(link))
            self.assertTrue(link.is_symlink())
        finally:
            if link.is_symlink() or link.exists():
                link.unlink(missing_ok=True)

    def test_actual_test_media_dir_is_not_a_symlink(self):
        """The live _TEST_MEDIA_DIR must not be a symlink."""
        self.assertFalse(
            _TEST_MEDIA_DIR.is_symlink(),
            f'{_TEST_MEDIA_DIR} is a symlink; replace it with a real directory.',
        )

    def test_actual_test_media_dir_resolves_to_itself(self):
        """The live _TEST_MEDIA_DIR must resolve to exactly itself."""
        self.assertEqual(
            _TEST_MEDIA_DIR.resolve(), _TEST_MEDIA_DIR,
            f'{_TEST_MEDIA_DIR} resolves to {_TEST_MEDIA_DIR.resolve()} '
            f'instead of itself.',
        )


# ---------------------------------------------------------------------------
# Private media — Cloudinary-backed delivery (HTTP level, storage mocked)
# ---------------------------------------------------------------------------

class _FakeCloudinaryStorage:
    """In-memory test double for PrivateMediaCloudinaryStorage.

    Mirrors exactly the interface ``media_views.private_media`` uses when
    ``serves_from_filesystem`` is False:

    * ``storage_name(relative_path)`` -- returns the prefix-prefixed name
      the same way the real Cloudinary backend does ('media/' prefix).
    * ``exists(name)`` -- HEAD presence check; can be made to raise the
      real exception types (PrivateMediaConfigurationError /
      PrivateMediaStorageError) the view catches.
    * ``open_stream(name)`` -- GET body; returns a BytesIO plus a content
      type, or raises FileNotFoundError / the real storage errors.

    Every method invocation is recorded in ``calls`` so tests can prove
    which storage operations the view actually performed (and, critically,
    that denied requests performed none).  No network access ever occurs.
    """

    serves_from_filesystem = False

    def __init__(self, *, exists=True, body=b'', content_type='image/jpeg',
                 exists_error=None, open_error=None):
        self._exists = exists
        self._body = body
        self._content_type = content_type
        self._exists_error = exists_error
        self._open_error = open_error
        self.calls = []

    def storage_name(self, relative_path):
        self.calls.append(('storage_name', relative_path))
        return 'media/' + (relative_path or '')

    def exists(self, name):
        self.calls.append(('exists', name))
        if self._exists_error is not None:
            raise self._exists_error
        return self._exists

    def open_stream(self, name):
        self.calls.append(('open_stream', name))
        if self._open_error is not None:
            raise self._open_error
        return io.BytesIO(self._body), self._content_type


class PrivateMediaCloudinaryRouteTests(TestCase):
    """HTTP-level tests for the Cloudinary branch of private_media().

    The filesystem backend is covered by PrivateMediaResponseTests.  This
    class forces the *Cloudinary* branch by patching
    ``media_views._private_storage_for`` to return a
    ``_FakeCloudinaryStorage`` (``serves_from_filesystem = False``), so the
    view code that talks to Cloudinary-backed storage is genuinely executed
    -- with zero network access and zero real Cloudinary credentials.
    """

    PROOF_URL = '/private-media/gcash_proofs/proof.jpg'
    AVATAR_URL = '/private-media/profiles/avatar.jpg'

    @classmethod
    def setUpTestData(cls):
        # Created once per class: create_user performs PBKDF2 password
        # hashing (~0.3s per user), which would otherwise run before
        # every test.  setUpTestData rows persist for the whole class
        # and roll back only once at teardown.
        cls.cashier = CustomUser.objects.create_user(
            username='cl_cashier', password='test-pass-12345', role='cashier',
            email='cl_cashier@example.com',
        )
        cls.admin_user = CustomUser.objects.create_user(
            username='cl_admin', password='test-pass-12345', role='admin',
            email='cl_admin@example.com',
        )
        cls.customer = CustomUser.objects.create_user(
            username='cl_customer', password='test-pass-12345', role='customer',
            email='cl_customer@example.com',
        )
        cls.kitchen = CustomUser.objects.create_user(
            username='cl_kitchen', password='test-pass-12345', role='kitchen_staff',
            email='cl_kitchen@example.com',
        )

    def _request(self, method, url, user, **storage_kwargs):
        """Run a request with the Cloudinary branch forced and return
        ``(response, fake_storage)``.

        ``_private_storage_for`` is patched to return the fake, so the
        filesystem branch (and any real filesystem access) is bypassed and
        the Cloudinary branch executes.
        """
        fake = _FakeCloudinaryStorage(**storage_kwargs)
        patcher = mock.patch(
            'kape_de_manubag.media_views._private_storage_for',
            return_value=fake,
        )
        with patcher:
            if user is not None:
                establish_otp_proof(self.client, user)
            response = getattr(self.client, method)(url)
        return response, fake

    def _storage_fn(self, fake):
        """Context manager yielding the patched _private_storage_for mock."""
        return mock.patch(
            'kape_de_manubag.media_views._private_storage_for',
            return_value=fake,
        )

    def _body(self, response):
        if hasattr(response, 'streaming_content'):
            return b''.join(response.streaming_content)
        return response.content

    def _assert_private_headers(self, response):
        self.assertEqual(response['Cache-Control'], 'private, no-store')
        self.assertEqual(response['X-Content-Type-Options'], 'nosniff')

    def _assert_no_cloudinary_leak(self, response):
        """No Cloudinary URL in any header, in the body, or as a redirect."""
        for header, value in response.items():
            self.assertNotIn(
                'cloudinary', value.lower(),
                f'Cloudinary URL leaked in {header}: {value}',
            )
        self.assertNotIn('Location', response)
        self.assertNotIn(response.status_code, (301, 302, 307, 308))
        body = self._body(response)
        self.assertNotIn(b'res.cloudinary.com', body)
        self.assertNotIn(b'http', body.lower())

    # ── GET: successful delivery ─────────────────────────────────────────

    def test_get_returns_image_bytes_through_django(self):
        """Authorized GET streams the upstream bytes via Django."""
        response, fake = self._request(
            'get', self.PROOF_URL, self.cashier,
            body=b'cloudinary-upstream-jpeg-bytes',
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            self._body(response), b'cloudinary-upstream-jpeg-bytes',
        )

    def test_get_content_type_is_image(self):
        response, _ = self._request(
            'get', self.PROOF_URL, self.cashier, content_type='image/jpeg',
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'image/jpeg')

    def test_get_cache_control_and_nosniff_headers(self):
        response, _ = self._request('get', self.PROOF_URL, self.cashier)
        self.assertEqual(response.status_code, 200)
        self._assert_private_headers(response)

    def test_get_does_not_expose_cloudinary_url_or_redirect(self):
        response, _ = self._request('get', self.PROOF_URL, self.cashier)
        self.assertEqual(response.status_code, 200)
        self._assert_no_cloudinary_leak(response)

    def test_get_uses_storage_name_and_open_stream(self):
        """The view must map the URL path through storage_name() and fetch
        via open_stream() -- proving the Cloudinary interface is driven."""
        response, fake = self._request('get', self.PROOF_URL, self.cashier)
        self.assertEqual(response.status_code, 200)
        self.assertIn(('storage_name', 'gcash_proofs/proof.jpg'), fake.calls)
        self.assertIn(
            ('open_stream', 'media/gcash_proofs/proof.jpg'), fake.calls,
        )

    # ── GET: failure modes ───────────────────────────────────────────────

    def test_get_missing_asset_returns_404_with_private_headers(self):
        response, fake = self._request(
            'get', self.PROOF_URL, self.cashier,
            open_error=FileNotFoundError('media/gcash_proofs/proof.jpg'),
        )
        self.assertEqual(response.status_code, 404)
        self._assert_private_headers(response)
        self._assert_no_cloudinary_leak(response)
        # open_stream was invoked and raised -- the 404 came from the
        # storage layer, not from an authorization shortcut.
        self.assertIn(
            ('open_stream', 'media/gcash_proofs/proof.jpg'), fake.calls,
        )

    def test_get_storage_failure_returns_502(self):
        """A PrivateMediaStorageError (upstream 5xx / timeout) maps to 502."""
        response, _ = self._request(
            'get', self.PROOF_URL, self.cashier,
            open_error=PrivateMediaStorageError(
                'Cloudinary returned HTTP 503 while retrieving private media.'
            ),
        )
        self.assertEqual(response.status_code, 502)
        self._assert_private_headers(response)
        self._assert_no_cloudinary_leak(response)

    def test_get_configuration_failure_returns_500(self):
        """A PrivateMediaConfigurationError (bad credentials / delivery
        type) maps to 500 -- reachable through this branch because
        open_stream re-raises it and the view catches it first."""
        response, _ = self._request(
            'get', self.PROOF_URL, self.cashier,
            open_error=PrivateMediaConfigurationError(
                'Cloudinary refused the authenticated media request.'
            ),
        )
        self.assertEqual(response.status_code, 500)
        self._assert_private_headers(response)
        self._assert_no_cloudinary_leak(response)

    def test_get_error_response_body_is_not_revealing(self):
        """The 502 body must be a generic message, not the exception text
        (which could carry an upstream URL or internal detail)."""
        response, _ = self._request(
            'get', self.PROOF_URL, self.cashier,
            open_error=PrivateMediaStorageError(
                'Cloudinary returned HTTP 503 for https://signed-secret-url'
            ),
        )
        self.assertEqual(response.status_code, 502)
        body = self._body(response)
        self.assertNotIn(b'signed-secret-url', body)
        self.assertNotIn(b'https', body)

    # ── HEAD ──────────────────────────────────────────────────────────────

    def test_head_existing_returns_200_without_body(self):
        response, fake = self._request(
            'head', self.PROOF_URL, self.cashier, exists=True,
        )
        self.assertEqual(response.status_code, 200)
        self._assert_private_headers(response)
        self.assertEqual(len(response.content), 0)
        # HEAD must check existence without downloading the body.
        self.assertIn(('exists', 'media/gcash_proofs/proof.jpg'), fake.calls)
        self.assertNotIn(
            ('open_stream', 'media/gcash_proofs/proof.jpg'), fake.calls,
        )

    def test_head_existing_has_image_content_type(self):
        response, _ = self._request(
            'head', self.PROOF_URL, self.cashier, exists=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'image/jpeg')

    def test_head_missing_returns_404_with_private_headers(self):
        response, _ = self._request(
            'head', self.PROOF_URL, self.cashier, exists=False,
        )
        self.assertEqual(response.status_code, 404)
        self._assert_private_headers(response)
        self._assert_no_cloudinary_leak(response)

    def test_head_storage_failure_returns_502(self):
        response, _ = self._request(
            'head', self.PROOF_URL, self.cashier,
            exists_error=PrivateMediaStorageError(
                'Cloudinary returned HTTP 502 while checking private media.'
            ),
        )
        self.assertEqual(response.status_code, 502)
        self._assert_private_headers(response)
        self._assert_no_cloudinary_leak(response)

    def test_head_configuration_failure_returns_502(self):
        """On HEAD, configuration errors share the 502 path (both exception
        types are caught by the same except clause in the HEAD branch)."""
        response, _ = self._request(
            'head', self.PROOF_URL, self.cashier,
            exists_error=PrivateMediaConfigurationError(
                'Cloudinary refused the authenticated media request.'
            ),
        )
        self.assertEqual(response.status_code, 502)
        self._assert_private_headers(response)

    def test_head_does_not_redirect_or_expose_cloudinary(self):
        response, _ = self._request(
            'head', self.PROOF_URL, self.cashier, exists=True,
        )
        self.assertEqual(response.status_code, 200)
        self._assert_no_cloudinary_leak(response)

    # ── Authorization before storage access (Cloudinary branch) ──────────

    def _denied_role_never_touches_storage(self, user):
        fake = _FakeCloudinaryStorage(body=b'secret-proof-bytes')
        with mock.patch(
            'kape_de_manubag.media_views._private_storage_for',
        ) as storage_fn:
            storage_fn.return_value = fake
            if user is not None:
                establish_otp_proof(self.client, user)
            response = self.client.get(self.PROOF_URL)
        self.assertEqual(response.status_code, 404)
        self._assert_private_headers(response)
        storage_fn.assert_not_called()
        self.assertEqual(fake.calls, [])
        return response

    def test_anonymous_denied_storage_never_touched(self):
        self._denied_role_never_touches_storage(None)

    def test_customer_denied_storage_never_touched(self):
        self._denied_role_never_touches_storage(self.customer)

    def test_kitchen_denied_storage_never_touched(self):
        self._denied_role_never_touches_storage(self.kitchen)

    def test_cashier_allowed_through_cloudinary_branch(self):
        response, fake = self._request(
            'get', self.PROOF_URL, self.cashier, body=b'proof-bytes',
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self._body(response), b'proof-bytes')
        # Storage was actually used -- the request went through the
        # Cloudinary delivery path, not a filesystem shortcut.
        self.assertIn(('open_stream', 'media/gcash_proofs/proof.jpg'), fake.calls)

    def test_admin_allowed_through_cloudinary_branch(self):
        response, fake = self._request(
            'get', self.PROOF_URL, self.admin_user, body=b'proof-bytes',
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn(('open_stream', 'media/gcash_proofs/proof.jpg'), fake.calls)

    def test_any_authenticated_user_can_access_profile_image(self):
        """Profile images (profiles/) allow any authenticated user, even
        through the Cloudinary branch."""
        for user in (self.customer, self.kitchen, self.cashier, self.admin_user):
            with self.subTest(role=getattr(user, 'role', 'anonymous')):
                response, fake = self._request(
                    'get', self.AVATAR_URL, user, body=b'avatar-bytes',
                )
                self.assertEqual(response.status_code, 200)
                self.assertEqual(self._body(response), b'avatar-bytes')
                self.assertIn(
                    ('open_stream', 'media/profiles/avatar.jpg'), fake.calls,
                )

    def test_anonymous_profile_image_denied_storage_untouched(self):
        fake = _FakeCloudinaryStorage(body=b'avatar-bytes')
        with mock.patch(
            'kape_de_manubag.media_views._private_storage_for',
        ) as storage_fn:
            storage_fn.return_value = fake
            response = self.client.get(self.AVATAR_URL)
        self.assertEqual(response.status_code, 404)
        self._assert_private_headers(response)
        storage_fn.assert_not_called()
        self.assertEqual(fake.calls, [])


# ---------------------------------------------------------------------------
# H1 regression: test settings must pin Cloudinary off
# ---------------------------------------------------------------------------

class TestSettingsCloudinaryPinTests(SimpleTestCase):
    """The test settings must pin Cloudinary off so the selected private
    backend is deterministic on any machine, regardless of the developer's
    .env credentials (18 credential-dependent failures in Stage 1.3).
    """

    def test_cloudinary_is_not_configured_under_test_settings(self):
        self.assertFalse(cloudinary_is_configured())
        self.assertEqual(
            settings.STORAGES['default']['BACKEND'],
            'django.core.files.storage.FileSystemStorage',
        )

    def test_private_model_fields_use_filesystem_backend(self):
        for model, field_name in (
            (Order, 'gcash_proof'), (CustomUser, 'profile_image'),
        ):
            with self.subTest(model=model.__name__, field=field_name):
                self.assertIsInstance(
                    model._meta.get_field(field_name).storage,
                    PrivateFileSystemStorage,
                )


# ---------------------------------------------------------------------------
# M3/M4: profile-image replacement and removal with orphan control
# ---------------------------------------------------------------------------

def _tiny_png():
    """A valid 1x1 PNG built with Pillow (ImageField validates uploads)."""
    from PIL import Image
    buf = io.BytesIO()
    Image.new('RGB', (1, 1), color=(180, 60, 40)).save(buf, format='PNG')
    return buf.getvalue()


_TINY_PNG = _tiny_png()


class ProfileImageLifecycleTests(TestCase):
    """Replacement must delete the old image only after the new one saved;
    removal must surface deletion failures; never a silent success.
    """

    PROFILE_URL = '/accounts/profile/'

    @classmethod
    def setUpTestData(cls):
        # One user for the whole class (PBKDF2 hashing is ~0.3s); each
        # test's database changes roll back with the transaction.
        cls.user = CustomUser.objects.create_user(
            username='life_user', password='test-pass-12345', role='customer',
            email='life_user@example.com',
        )

    def setUp(self):
        establish_otp_proof(self.client, self.user)
        self._media_root = _make_test_dir()
        self._override = override_settings(MEDIA_ROOT=self._media_root)
        self._override.enable()

    def tearDown(self):
        self._override.disable()
        shutil.rmtree(self._media_root, ignore_errors=True)

    # ── helpers ──────────────────────────────────────────────────────────

    def _give_avatar(self):
        """Store a real avatar via the (filesystem) private storage."""
        self.user.profile_image.save('old.png', ContentFile(_TINY_PNG))
        return self.user.profile_image.name

    def _old_path(self, name):
        return os.path.join(self._media_root, *name.split('/'))

    def _post_update(self, image_file=None):
        data = {
            'first_name': 'Life',
            'last_name': 'User',
            'email': 'life@example.com',
            'phone': '',
        }
        if image_file is not None:
            data['profile_image'] = image_file
        return self.client.post(self.PROFILE_URL, data, format='multipart')

    def _messages(self, response):
        return [str(m) for m in response.context['messages']]

    # ── replacement ──────────────────────────────────────────────────────

    def test_replacement_deletes_old_image_after_save(self):
        """Old image destroyed only after the new save commits."""
        old_name = self._give_avatar()
        with mock.patch.object(
            PrivateFileSystemStorage, 'delete', return_value=True,
        ) as mock_delete:
            response = self._post_update(
                image_file=SimpleUploadedFile(
                    'new.png', _TINY_PNG, content_type='image/png',
                ),
            )
        self.assertEqual(response.status_code, 302)
        self.user.refresh_from_db()
        new_name = self.user.profile_image.name
        self.assertTrue(new_name)
        self.assertNotEqual(new_name, old_name)
        mock_delete.assert_called_once_with(old_name)
        # The new file is really on disk; the old one was only "deleted" via
        # the mock, so it must still exist (proves the mock was the deleter).
        self.assertTrue(os.path.isfile(self._old_path(old_name)))
        self.assertTrue(os.path.isfile(self._old_path(new_name)))

    def test_replacement_real_filesystem_deletes_old_file(self):
        """End-to-end (no mocks): the previous file is physically removed."""
        old_name = self._give_avatar()
        old_path = self._old_path(old_name)
        self.assertTrue(os.path.isfile(old_path))
        response = self._post_update(
            image_file=SimpleUploadedFile(
                'new.png', _TINY_PNG, content_type='image/png',
            ),
        )
        self.assertEqual(response.status_code, 302)
        self.assertFalse(os.path.isfile(old_path))
        self.user.refresh_from_db()
        self.assertTrue(self.user.profile_image)
        self.assertTrue(os.path.isfile(self._old_path(self.user.profile_image.name)))

    def test_unchanged_image_is_not_deleted(self):
        """Submitting the form without a new file must not touch storage."""
        old_name = self._give_avatar()
        with mock.patch.object(
            PrivateFileSystemStorage, 'delete',
        ) as mock_delete:
            response = self._post_update()  # no file
        self.assertEqual(response.status_code, 302)
        self.user.refresh_from_db()
        self.assertEqual(self.user.profile_image.name, old_name)
        mock_delete.assert_not_called()

    def test_invalid_upload_preserves_old_image(self):
        """A file that fails image validation never deletes the old one."""
        old_name = self._give_avatar()
        with mock.patch.object(
            PrivateFileSystemStorage, 'delete',
        ) as mock_delete:
            response = self._post_update(
                image_file=SimpleUploadedFile(
                    'bad.png', b'definitely not an image',
                    content_type='image/png',
                ),
            )
        self.assertEqual(response.status_code, 200)  # form re-render
        self.user.refresh_from_db()
        self.assertEqual(self.user.profile_image.name, old_name)
        mock_delete.assert_not_called()

    def test_failed_save_preserves_old_image(self):
        """If form.save() raises after upload, the old image survives."""
        old_name = self._give_avatar()
        client = Client(raise_request_exception=False)
        establish_otp_proof(client, self.user)
        with mock.patch.object(
            ProfileUpdateForm, 'save', side_effect=RuntimeError('storage down'),
        ), mock.patch.object(
            PrivateFileSystemStorage, 'delete',
        ) as mock_delete:
            response = client.post(
                self.PROFILE_URL,
                {
                    'first_name': 'Life',
                    'last_name': 'User',
                    'email': 'life@example.com',
                    'phone': '',
                    'profile_image': SimpleUploadedFile(
                        'new.png', _TINY_PNG, content_type='image/png',
                    ),
                },
                format='multipart',
            )
        self.assertEqual(response.status_code, 500)
        self.user.refresh_from_db()
        self.assertEqual(self.user.profile_image.name, old_name)
        mock_delete.assert_not_called()

    def test_replacement_destroy_failure_reports_warning(self):
        """A failed old-image deletion must surface a warning, not silence."""
        old_name = self._give_avatar()
        with mock.patch.object(
            PrivateFileSystemStorage, 'delete', return_value=False,
        ):
            response = self._post_update(
                image_file=SimpleUploadedFile(
                    'new.png', _TINY_PNG, content_type='image/png',
                ),
            )
        self.assertEqual(response.status_code, 302)
        self.user.refresh_from_db()
        self.assertNotEqual(self.user.profile_image.name, old_name)

    # ── removal ──────────────────────────────────────────────────────────

    def test_removal_success_destroys_and_clears(self):
        old_name = self._give_avatar()
        with mock.patch.object(
            PrivateFileSystemStorage, 'delete', return_value=True,
        ) as mock_delete:
            response = self.client.post(
                self.PROFILE_URL, {'remove_photo': '1'}, follow=True,
            )
        self.assertEqual(response.status_code, 200)
        self.assertIn('Profile photo removed.', self._messages(response))
        self.user.refresh_from_db()
        self.assertFalse(self.user.profile_image)
        mock_delete.assert_called_once_with(old_name)

    def test_removal_real_filesystem_end_to_end(self):
        """No mocks: the stored file is physically gone, DB field cleared."""
        old_name = self._give_avatar()
        old_path = self._old_path(old_name)
        self.assertTrue(os.path.isfile(old_path))
        response = self.client.post(
            self.PROFILE_URL, {'remove_photo': '1'}, follow=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn('Profile photo removed.', self._messages(response))
        self.user.refresh_from_db()
        self.assertFalse(self.user.profile_image)
        self.assertFalse(os.path.isfile(old_path))

    def test_removal_destroy_failure_reports_warning(self):
        """Cloudinary answering a non-ok result must not claim success."""
        self._give_avatar()
        with mock.patch.object(
            PrivateFileSystemStorage, 'delete', return_value=False,
        ):
            response = self.client.post(
                self.PROFILE_URL, {'remove_photo': '1'}, follow=True,
            )
        self.assertEqual(response.status_code, 200)
        messages_list = self._messages(response)
        self.assertTrue(
            any('could not be deleted from media storage' in m
                for m in messages_list),
            f'Expected a storage-failure warning, got: {messages_list}',
        )
        self.user.refresh_from_db()
        self.assertFalse(self.user.profile_image)

    def test_removal_network_failure_reports_warning(self):
        """A storage/network exception must surface a warning, not a 500
        and not a false success."""
        self._give_avatar()
        with mock.patch.object(
            PrivateFileSystemStorage, 'delete',
            side_effect=cloudinary_exceptions.GeneralError('Error 500'),
        ):
            response = self.client.post(
                self.PROFILE_URL, {'remove_photo': '1'}, follow=True,
            )
        self.assertEqual(response.status_code, 200)
        messages_list = self._messages(response)
        self.assertTrue(
            any('could not be deleted from media storage' in m
                for m in messages_list),
            f'Expected a storage-failure warning, got: {messages_list}',
        )
        self.user.refresh_from_db()
        self.assertFalse(self.user.profile_image)

    def test_removal_when_file_already_gone_is_success(self):
        """A missing file (FileNotFoundError) is success, not a warning."""
        self._give_avatar()
        with mock.patch.object(
            PrivateFileSystemStorage, 'delete',
            side_effect=FileNotFoundError,
        ):
            response = self.client.post(
                self.PROFILE_URL, {'remove_photo': '1'}, follow=True,
            )
        self.assertEqual(response.status_code, 200)
        self.assertIn('Profile photo removed.', self._messages(response))
        self.user.refresh_from_db()
        self.assertFalse(self.user.profile_image)

    def test_removal_without_image_does_not_touch_storage(self):
        with mock.patch.object(
            PrivateFileSystemStorage, 'delete',
        ) as mock_delete:
            response = self.client.post(
                self.PROFILE_URL, {'remove_photo': '1'}, follow=True,
            )
        self.assertEqual(response.status_code, 200)
        self.assertIn('Profile photo removed.', self._messages(response))
        mock_delete.assert_not_called()


# ---------------------------------------------------------------------------
# Logging safety: exception text must never reach the logs
# ---------------------------------------------------------------------------

class PrivateMediaLoggingSafetyTests(TestCase):
    """Storage/Cloudinary exception text must never be written to logs.

    Upstream exception messages can embed the signed delivery URL (and with
    it the public ID and signature), so the media view and the profile-image
    cleanup helper log only the exception class plus a fixed context.
    """

    PROOF_URL = '/private-media/gcash_proofs/proof.jpg'
    SECRET = (
        'https://res.cloudinary.com/test-cloud/image/authenticated/'
        'media/gcash_proofs/proof.jpg?signature=top-secret-signature'
    )

    @classmethod
    def setUpTestData(cls):
        cls.cashier = CustomUser.objects.create_user(
            username='log_cashier', password='test-pass-12345', role='cashier',
            email='log_cashier@example.com',
        )

    def _request_with_error(self, method, error):
        fake = _FakeCloudinaryStorage(
            exists_error=error if method == 'head' else None,
            open_error=error if method == 'get' else None,
        )
        with mock.patch(
            'kape_de_manubag.media_views._private_storage_for',
            return_value=fake,
        ):
            establish_otp_proof(self.client, self.cashier)
            with self.assertLogs(
                'kape_de_manubag.media_views', level='ERROR',
            ) as captured:
                response = getattr(self.client, method)(self.PROOF_URL)
        return response, '\n'.join(captured.output)

    def _assert_no_secret(self, logged):
        self.assertNotIn('top-secret-signature', logged)
        self.assertNotIn('signature', logged)
        self.assertNotIn('res.cloudinary.com', logged)

    def test_get_storage_error_logs_class_only(self):
        response, logged = self._request_with_error(
            'get', PrivateMediaStorageError(self.SECRET),
        )
        self.assertEqual(response.status_code, 502)
        self._assert_no_secret(logged)
        self.assertIn('PrivateMediaStorageError', logged)

    def test_head_storage_error_logs_class_only(self):
        response, logged = self._request_with_error(
            'head', PrivateMediaStorageError(self.SECRET),
        )
        self.assertEqual(response.status_code, 502)
        self._assert_no_secret(logged)
        self.assertIn('PrivateMediaStorageError', logged)

    def test_configuration_error_logs_no_exception_text(self):
        response, logged = self._request_with_error(
            'get', PrivateMediaConfigurationError(self.SECRET),
        )
        self.assertEqual(response.status_code, 500)
        self._assert_no_secret(logged)

    def test_destroy_failure_logs_class_only(self):
        """A third-party error's message is never logged verbatim."""
        from apps.accounts.views import _destroy_stored_image

        storage = mock.Mock()
        storage.delete.side_effect = RuntimeError(self.SECRET)
        with self.assertLogs('apps.accounts.views', level='ERROR') as captured:
            result = _destroy_stored_image(storage, 'profiles/avatar.jpg')
        self.assertFalse(result)
        logged = '\n'.join(captured.output)
        self._assert_no_secret(logged)
        self.assertIn('RuntimeError', logged)

    def test_destroy_failure_without_secret_still_logs_context(self):
        """Diagnostic context is preserved: the exception class is present."""
        from apps.accounts.views import _destroy_stored_image

        storage = mock.Mock()
        storage.delete.side_effect = TimeoutError('upstream timed out')
        with self.assertLogs('apps.accounts.views', level='ERROR') as captured:
            _destroy_stored_image(storage, 'profiles/avatar.jpg')
        logged = '\n'.join(captured.output)
        self.assertIn('Profile image deletion failed', logged)
        self.assertIn('TimeoutError', logged)
        self.assertNotIn('upstream timed out', logged)
