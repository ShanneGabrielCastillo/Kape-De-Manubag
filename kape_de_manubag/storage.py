"""Media storage backends for Kape De Manubag.

The project keeps two independent media trust levels:

* **Public** media (product, category and GCash QR images) uses Django's
  ``default`` storage -- ``MediaCloudinaryStorage`` when Cloudinary is
  configured, ``FileSystemStorage`` otherwise.  That behaviour is unchanged.

* **Private** media (customer GCash payment screenshots and user profile
  images) must never be readable by an anonymous visitor, so it uses the
  backends defined here:
    - ``PrivateMediaCloudinaryStorage`` -- uploads with Cloudinary delivery
      type ``authenticated`` and hands out **only** the application's own
      ``/private-media/`` URLs.  The signed Cloudinary URL is an internal
      detail used exclusively for server-side retrieval; it is never returned
      by ``url()`` and therefore never reaches the browser.
    - ``PrivateFileSystemStorage`` -- writes to the same ``MEDIA_ROOT`` but
      reports ``/private-media/`` as its base URL, with ``0600`` file
      permissions for newly created files.

Delivery model: ``media_views.private_media`` authenticates and authorizes the
request *before* touching either backend, then streams the bytes back through
Django.  No private image is ever fetched directly from Cloudinary by a
browser, so authorization is re-checked on every request instead of once per
page render.

Deletion safety: ``exists``, ``size``, the pre-fetch check in
``open_stream`` and the pre-fetch check in ``_open`` consult the Cloudinary
**Admin API** (the authoritative origin), never the CDN-fronted delivery URL,
because the CDN edge can keep answering 200 for a deleted asset until
``invalidate=True`` propagates.

That pre-check narrows the race window; it does not close it.  The gap is
not microsecond- or millisecond-scale in any guaranteed sense:

1. The Admin API existence check and the CDN delivery fetch are two separate
   network requests, so at minimum one full round trip separates them.
2. The interval is therefore normally tens or hundreds of milliseconds, and
   it can be longer under load, retries, connection re-use or a slow origin.
3. ``invalidate=True`` only *requests* an edge purge; Cloudinary performs the
   invalidation asynchronously, so a cached copy can stay deliverable after a
   destroy has already returned success.
4. A deletion that lands after the Admin API check but before or during the
   delivery fetch can therefore still be served, because the fetch itself
   does not re-consult the origin.
5. The pre-check mitigates the "asset was already deleted before the request"
   case -- the origin lookup fails, so no delivery request is made at all --
   but it does not eliminate races with a deletion happening concurrently
   with the request.
6. Under the current configuration the signed retrieval URLs are permanent
   (no ``auth_token`` is configured, so no expiry is embedded), which is why
   they are never returned to a browser.  Closing the remaining window would
   require time-limited access tokens, which need an account-level
   ``auth token key`` that cannot be configured from this codebase.

``private_storage`` is the selector used by the model fields.  It is a plain
module-level function (not a lambda) so Django can serialize it into
migrations, keeping the migration independent of the environment that
generated it.
"""

import mimetypes
import os

import cloudinary
import cloudinary.api
import cloudinary.uploader
from cloudinary import exceptions as cloudinary_exceptions
import requests
from cloudinary_storage.storage import MediaCloudinaryStorage
from django.conf import settings
from django.core.files.base import ContentFile
from django.core.files.storage import FileSystemStorage
from django.utils.deconstruct import deconstructible

from kape_de_manubag.media_config import cloudinary_config_present

#: Cloudinary delivery type for assets that must not be publicly readable.
AUTHENTICATED_DELIVERY_TYPE = 'authenticated'

#: Tag applied to private uploads so they can never be confused with the
#: public ``media`` tag when enumerating assets (see ``listdir``).
PRIVATE_MEDIA_TAG = 'media-private'

#: Fallback content type when a filename has no usable extension.
GENERIC_CONTENT_TYPE = 'application/octet-stream'

#: Connection / read timeouts (seconds) for Cloudinary retrieval.  A stalled
#: upstream must never occupy a Gunicorn worker indefinitely.
_CLOUDINARY_CONNECT_TIMEOUT = 5
_CLOUDINARY_READ_TIMEOUT = 20
#: Timeout (seconds) for Cloudinary Admin API lookups (existence/size).
_CLOUDINARY_ADMIN_TIMEOUT = 10


class PrivateMediaStorageError(Exception):
    """A private-media read failed for a reason that is not "missing"."""


class PrivateMediaConfigurationError(PrivateMediaStorageError):
    """Cloudinary refused the request (bad credentials / delivery type)."""


def cloudinary_is_configured():
    """Return True when all three Cloudinary settings are present.

    Uses the same predicate as ``settings.STORAGES`` so the public and private
    backends can never disagree about which environment they are running in.
    """
    return cloudinary_config_present(getattr(settings, 'CLOUDINARY_STORAGE', None))


class _CloudinaryResponseFile:
    """File-like wrapper that streams a Cloudinary HTTP response.

    ``FileResponse`` drives this with ``read(block_size)`` until ``b''``, so
    image bytes are relayed in chunks rather than being buffered whole.  It
    exposes ``size`` only when the upstream ``Content-Length`` is known, which
    is what ``FileResponse`` uses to set ``Content-Length``.
    """

    block_size = 64 * 1024

    def __init__(self, response):
        self._response = response
        self._bytes_read = 0
        length = response.headers.get('content-length')
        self._expected_size = int(length) if length and length.isdigit() else None
        if self._expected_size is not None:
            self.size = self._expected_size
        # Content-Length describes the *encoded* body.  When the upstream
        # applies a content encoding, the decoded byte count legitimately
        # differs, so completeness can only be verified for identity encoding.
        encoding = (response.headers.get('content-encoding') or '').strip().lower()
        self._verify_complete = (
            self._expected_size is not None and encoding in ('', 'identity')
        )

    def _stream_error(self, reason):
        """Build a sanitized stream error that carries no upstream detail."""
        return PrivateMediaStorageError(
            f'Cloudinary stream failed while reading private media ({reason}).'
        )

    def _close_quietly(self):
        """Release the upstream connection without masking the real error."""
        try:
            self.close()
        except Exception:
            pass

    def read(self, amount=-1):
        """Read the next chunk, translating transport failures.

        ``requests``/``urllib3`` exceptions raised here embed the signed URL
        in their message, so they are converted to a fixed, URL-free
        ``PrivateMediaStorageError`` with the exception chain suppressed.
        This runs during ``FileResponse`` iteration (the response is read
        lazily), not merely when the response is constructed.

        A stream that ends before the declared ``Content-Length`` raises
        instead of returning ``b''``, so a truncated image is never delivered
        as a complete response.
        """
        try:
            chunk = self._response.raw.read(amount, decode_content=True)
        except Exception as exc:
            self._close_quietly()
            raise self._stream_error(type(exc).__name__) from None

        if chunk:
            self._bytes_read += len(chunk)
            return chunk

        if self._verify_complete and self._bytes_read < self._expected_size:
            self._close_quietly()
            raise self._stream_error(
                f'incomplete payload, {self._bytes_read} of '
                f'{self._expected_size} bytes'
            ) from None
        return chunk

    def close(self):
        self._response.close()


@deconstructible
class PrivateMediaCloudinaryStorage(MediaCloudinaryStorage):
    """Cloudinary storage for assets that must never be publicly readable.

    ``MediaCloudinaryStorage`` assumes the default ``upload`` delivery type:
    it uploads, builds URLs and deletes without ever passing ``type``.  For
    private media all of those must use ``authenticated`` -- otherwise the
    original asset is uploaded as public (a derived public URL is then
    reachable even if the "private" URL is signed).

    ``url()`` is deliberately overridden to return the *application's*
    ``/private-media/`` URL.  The signed Cloudinary URL lives only in
    ``_authenticated_url()`` and is used for server-side retrieval by
    ``_open``/``open_stream``/``exists``/``size``.  This is what keeps the
    permanent signed URL out of HTML, JSON and response headers.
    """

    DELIVERY_TYPE = AUTHENTICATED_DELIVERY_TYPE
    TAG = PRIVATE_MEDIA_TAG
    serves_from_filesystem = False

    # ── upload ───────────────────────────────────────────────────────────

    def _upload(self, name, content):
        """Upload with delivery type ``authenticated``.

        Same options as the parent (use the original filename, keep the
        folder, tag the asset) plus the delivery type that makes the asset
        unreachable without a signature.
        """
        options = {
            'use_filename': True,
            'resource_type': self._get_resource_type(name),
            'tags': self.TAG,
            'type': self.DELIVERY_TYPE,
        }
        folder = os.path.dirname(name)
        if folder:
            options['folder'] = folder
        return cloudinary.uploader.upload(content, **options)

    # ── name <-> URL mapping (shared contract with the filesystem backend) ─

    def _prefix(self):
        """Return the Cloudinary public-ID prefix including its trailing slash."""
        prefix = self._get_prefix().lstrip('/')
        return prefix if not prefix or prefix.endswith('/') else prefix + '/'

    def private_media_path(self, name):
        """Return the ``/private-media/`` relative path for a stored name.

        Stored Cloudinary public IDs are prefix-prefixed (``media/gcash_proofs/x``)
        while local filesystem names are not (``gcash_proofs/x.jpg``).  Stripping
        the prefix here is what lets one URL shape serve both backends.
        """
        name = name or ''
        prefix = self._prefix()
        if prefix and name.startswith(prefix):
            return name[len(prefix):]
        return name

    def storage_name(self, relative_path):
        """Inverse of :meth:`private_media_path`."""
        relative_path = relative_path or ''
        if not relative_path:
            return self._prefix()
        return self._prepend_prefix(relative_path)

    def url(self, name):
        """Return the application URL, never a Cloudinary URL.

        ``FileField.url`` and the Django admin both call this; returning the
        ``/private-media/`` route keeps the browser talking to Django, which
        re-authorizes every request.
        """
        return settings.PRIVATE_MEDIA_URL + self.private_media_path(name)

    # ── Cloudinary retrieval (internal only) ─────────────────────────────

    def _authenticated_url(self, name):
        """Build the signed Cloudinary URL used for *internal* retrieval only."""
        return cloudinary.CloudinaryResource(
            self._prepend_prefix(name),
            type=self.DELIVERY_TYPE,
            default_resource_type=self._get_resource_type(name),
        ).build_url(sign_url=True)

    def _raise_for_status(self, status_code):
        """Translate a non-success Cloudinary status into a clear error."""
        if status_code in (401, 403):
            raise PrivateMediaConfigurationError(
                'Cloudinary refused the authenticated media request. Verify that '
                'authenticated delivery is enabled for the account and that the '
                'API credentials match the stored assets.'
            )
        raise PrivateMediaStorageError(
            f'Cloudinary returned HTTP {status_code} while retrieving private media.'
        )

    def _fetch(self, name, stream):
        """GET a private asset, with bounded timeouts and explicit errors."""
        try:
            response = requests.get(
                self._authenticated_url(name),
                stream=stream,
                timeout=(_CLOUDINARY_CONNECT_TIMEOUT, _CLOUDINARY_READ_TIMEOUT),
            )
        except requests.RequestException as exc:
            # Never chain the exception: its message contains the signed URL,
            # and that must not end up in logs or tracebacks.
            raise PrivateMediaStorageError(
                f'Cloudinary request failed ({type(exc).__name__}) for private media.'
            ) from None

        if response.status_code == 200:
            return response

        status_code = response.status_code
        response.close()
        if status_code == 404:
            raise FileNotFoundError(name)
        self._raise_for_status(status_code)

    def open_stream(self, name):
        """Return ``(file_like, content_type)`` for streaming through Django.

        Deletion safety: an authoritative Admin API existence check runs
        FIRST, so an asset deleted at the origin is rejected (404) even
        while the CDN edge still serves it during the ``invalidate=True``
        propagation window.  The check and the fetch are separate network
        requests, so the residual race window is one extra round trip (tens
        to hundreds of milliseconds, longer under load) and Cloudinary's CDN
        invalidation is asynchronous -- see the module docstring.  The check
        removes stale-edge delivery for assets already deleted before the
        request; it cannot guarantee that an asset deleted concurrently with
        the request is never delivered.

        The returned object reads in chunks from the upstream response, so the
        image is never buffered whole.  The caller owns it and must close it
        (``FileResponse`` does this on request completion).
        """
        self._admin_resource(name)  # raises FileNotFoundError when gone
        response = self._fetch(name, stream=True)
        content_type = (response.headers.get('content-type') or '').split(';')[0].strip()
        if not content_type.startswith('image/'):
            content_type = GENERIC_CONTENT_TYPE
        return _CloudinaryResponseFile(response), content_type

    def _open(self, name, mode='rb'):
        """Return the asset as an in-memory ``ContentFile``.

        Used by the Django storage API (``storage.open(...)``).  Applies the
        same authoritative existence policy as :meth:`open_stream`: the Admin
        API lookup runs BEFORE any byte is fetched, so a missing asset raises
        ``FileNotFoundError`` without ever issuing a CDN delivery request (a
        deleted asset must not be served from a stale edge cache).

        This path does buffer the whole image -- that is the storage
        contract's shape, not a claim about streaming.  HTTP delivery uses
        :meth:`open_stream`, which streams.
        """
        self._admin_resource(name)  # raises FileNotFoundError when gone
        response = self._fetch(name, stream=False)
        try:
            content = response.content
        finally:
            response.close()

        file = ContentFile(content)
        file.name = name
        file.mode = mode
        return file

    # ── authoritative existence / size (Admin API) ───────────────────────
    def _admin_resource(self, name):
        """Look the asset up on the Cloudinary Admin API (the origin).

        The delivery URL is served from Cloudinary's CDN edge, which can
        keep answering 200 for a deleted asset until ``invalidate=True``
        propagates.  The Admin API always answers from the origin, so this
        is the only authoritative existence check.

        Exception mapping (``cloudinary.exceptions``):

        * ``NotFound`` (HTTP 404)        -> ``FileNotFoundError`` (missing)
        * ``AuthorizationRequired`` (401) or ``NotAllowed`` (403)
                                        -> ``PrivateMediaConfigurationError``
        * ``RateLimited`` (420), ``BadRequest`` (400), ``GeneralError``
          (5xx, and network/socket failures the SDK wraps in it), and any
          unexpected exception
                                        -> ``PrivateMediaStorageError``

        A service error is NEVER reported as a missing asset.  Exception
        chains are suppressed (``from None``) so no API detail can leak
        into logs or tracebacks.
        """
        public_id = self._prepend_prefix(name)
        try:
            return cloudinary.api.resource(
                public_id,
                resource_type=self._get_resource_type(name),
                type=self.DELIVERY_TYPE,
                timeout=_CLOUDINARY_ADMIN_TIMEOUT,
            )
        except cloudinary_exceptions.NotFound:
            raise FileNotFoundError(name) from None
        except cloudinary_exceptions.AuthorizationRequired:
            raise PrivateMediaConfigurationError(
                'Cloudinary refused the Admin API private-media lookup. '
                'Verify the API credentials and the authenticated delivery '
                'configuration.'
            ) from None
        except cloudinary_exceptions.NotAllowed:
            raise PrivateMediaConfigurationError(
                'Cloudinary denied the Admin API private-media lookup. '
                'Verify the API key permissions for this account.'
            ) from None
        except cloudinary_exceptions.RateLimited:
            raise PrivateMediaStorageError(
                'Cloudinary rate-limited the private media lookup; retry '
                'the request shortly.'
            ) from None
        except cloudinary_exceptions.Error as exc:
            # BadRequest, GeneralError (incl. socket/network failures the
            # SDK wraps), and any future exception subclasses.
            raise PrivateMediaStorageError(
                f'Cloudinary Admin API lookup failed ({type(exc).__name__}).'
            ) from None
        except Exception as exc:
            # Defensive: anything the SDK did not translate.
            raise PrivateMediaStorageError(
                f'Cloudinary Admin API lookup failed ({type(exc).__name__}).'
            ) from None

    def exists(self, name):
        """Authoritative existence check via the Admin API.

        Only a genuine ``NotFound`` maps to False.  Authentication,
        permission, rate-limit, network and server errors all raise -- a
        service error is never silently reported as a missing asset.
        """
        try:
            self._admin_resource(name)
        except FileNotFoundError:
            return False
        return True

    def size(self, name):
        """Return the asset size in bytes, or raise ``FileNotFoundError``.

        Uses the authoritative Admin API record; the CDN's HEAD response is
        not trustworthy right after a deletion.
        """
        resource = self._admin_resource(name)
        size_bytes = resource.get('bytes') if resource else None
        if not isinstance(size_bytes, int) or size_bytes < 0:
            raise PrivateMediaStorageError(
                'Cloudinary returned no asset size for private media.'
            )
        return size_bytes

    # ── deletion ─────────────────────────────────────────────────────────

    def delete(self, name):
        """Destroy the authenticated asset rather than a public one.

        ``result == 'ok'`` means destroyed.  ``'not found'`` means the asset
        is already gone, which is success for the caller's purpose
        (orphan cleanup), so it is also True.  Any other response is a
        genuine failure and returns False.  SDK/API/network errors raise
        ``PrivateMediaStorageError`` with the chain suppressed so no
        credential or request detail can leak through tracebacks.
        """
        try:
            response = cloudinary.uploader.destroy(
                self._prepend_prefix(name),
                invalidate=True,
                resource_type=self._get_resource_type(name),
                type=self.DELIVERY_TYPE,
            )
        except cloudinary_exceptions.Error as exc:
            raise PrivateMediaStorageError(
                f'Cloudinary destroy failed ({type(exc).__name__}).'
            ) from None
        except Exception as exc:
            raise PrivateMediaStorageError(
                f'Cloudinary destroy failed ({type(exc).__name__}).'
            ) from None
        result = response.get('result') if isinstance(response, dict) else None
        return result in ('ok', 'not found')

    # ── enumeration ──────────────────────────────────────────────────────

    def _private_public_ids(self, query_prefix):
        """Return private public IDs under ``query_prefix``.

        ``cloudinary_storage.helpers.get_resources_by_path`` hardcodes
        ``type='upload'`` and filters on the shared public tag, so the inherited
        ``listdir`` would enumerate *public* assets.  This queries the
        authenticated delivery type and the private tag instead.
        """
        public_ids = []
        next_cursor = None
        while True:
            options = {
                'type': self.DELIVERY_TYPE,
                'prefix': query_prefix,
                'resource_type': self.RESOURCE_TYPE,
                'max_results': 500,
                'tags': True,
            }
            if next_cursor:
                options['next_cursor'] = next_cursor
            response = cloudinary.api.resources(**options)
            for resource in response.get('resources') or []:
                if PRIVATE_MEDIA_TAG in (resource.get('tags') or []):
                    public_ids.append(resource.get('public_id') or '')
            next_cursor = response.get('next_cursor')
            if not next_cursor:
                return public_ids

    def listdir(self, path):
        """List authenticated, privately tagged assets under ``path``."""
        relative_prefix = self._normalize_path(path or '')
        query_prefix = (
            self._prepend_prefix(relative_prefix) if relative_prefix
            else self._prefix()
        )
        directories = set()
        files = []
        for public_id in self._private_public_ids(query_prefix):
            name = self.private_media_path(public_id)
            tail = (
                name[len(relative_prefix):]
                if relative_prefix and name.startswith(relative_prefix)
                else name
            )
            if not tail:
                continue
            if '/' in tail:
                directories.add(tail.split('/', 1)[0])
            else:
                files.append(tail)
        return sorted(directories), files


@deconstructible
class PrivateFileSystemStorage(FileSystemStorage):
    """Filesystem storage for private media with a non-public base URL.

    Files are written under ``MEDIA_ROOT`` using the field's existing
    ``upload_to`` path, so relative filenames are preserved.  ``location`` is
    intentionally left unset so ``MEDIA_ROOT`` is resolved dynamically
    (``override_settings(MEDIA_ROOT=...)`` keeps working in tests).

    Newly created files are ``0600`` and newly created directories ``0700``.
    Django only applies these modes to what it creates during a save, so
    existing files keep whatever permissions they already had -- correcting
    those needs a separately approved permissions migration.

    ``base_url`` is only used to build URLs -- it is *not* an access control.
    Access control lives in ``media_views.private_media``, which authorizes
    the request before any file is opened.
    """

    serves_from_filesystem = True

    #: Mode for new private files: owner read/write only.
    PRIVATE_FILE_MODE = 0o600

    #: Mode for new private directories created by this storage.
    PRIVATE_DIRECTORY_MODE = 0o700

    def __init__(self, location=None, base_url=None, *args, **kwargs):
        kwargs.setdefault('file_permissions_mode', self.PRIVATE_FILE_MODE)
        kwargs.setdefault('directory_permissions_mode', self.PRIVATE_DIRECTORY_MODE)
        super().__init__(
            location=location,
            base_url=base_url or settings.PRIVATE_MEDIA_URL,
            *args,
            **kwargs,
        )

    # ── name <-> URL mapping (shared contract with the Cloudinary backend) ─

    def private_media_path(self, name):
        """Local names are already relative to ``/private-media/``."""
        return name or ''

    def storage_name(self, relative_path):
        """Local storage names are identical to the URL path."""
        return relative_path

    def open_stream(self, name):
        """Return ``(file_object, content_type)`` for streaming to the client."""
        content_type = mimetypes.guess_type(name)[0] or GENERIC_CONTENT_TYPE
        return self.open(name, 'rb'), content_type


def private_storage():
    """Return the private storage backend for the current configuration.

    Kept as a module-level function so migrations can serialize it as
    ``kape_de_manubag.storage.private_storage`` and the concrete backend is
    chosen at runtime instead of being frozen into the migration.
    """
    if cloudinary_is_configured():
        return PrivateMediaCloudinaryStorage()
    return PrivateFileSystemStorage()
