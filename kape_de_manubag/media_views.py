"""Authorization-aware serving of media through Django.

No private image is ever handed to the browser as a storage URL.  Both private
backends (authenticated Cloudinary and the local filesystem) are reached
server-side by ``private_media``, which authenticates and authorizes the
request *before* touching storage and then streams the bytes back.  That means
authorization is re-evaluated on every request, and a shared link to an image
cannot outlive the viewer's session.

Two routes exist:

* ``/media/<path>`` -- public media, restricted to an explicit allowlist of
  directories (products, categories, GCash QR).  Anything else 404s, so
  ``gcash_proofs/`` and ``profiles/`` can never leak through the public route.

* ``/private-media/<path>`` -- private media.  Authentication and role checks
  run *before* any storage access; unauthorized requests get a 404 (no
  redirect, no login page, no message framework) so the response is always
  either an image or "not found".  Every response from this route -- including
  404s -- carries ``Cache-Control: private, no-store`` and
  ``X-Content-Type-Options: nosniff`` so that neither the browser nor any
  intermediate cache retains the fact that the request was made.
"""

import logging
import mimetypes
import os

from django.conf import settings
from django.http import FileResponse, Http404, HttpResponse
from django.views.decorators.http import require_safe
from django.views.static import serve as serve_static

from kape_de_manubag.storage import (
    GENERIC_CONTENT_TYPE,
    PrivateMediaConfigurationError,
    PrivateMediaStorageError,
)

logger = logging.getLogger(__name__)

#: Directories that may be served through the public media route.
PUBLIC_MEDIA_DIRECTORIES = frozenset({'products', 'categories', 'gcash_qr'})

#: Directories that may be served through the private media route.
PRIVATE_MEDIA_DIRECTORIES = frozenset({'gcash_proofs', 'profiles'})

PUBLIC_CACHE_CONTROL = 'public, max-age=3600'
PRIVATE_CACHE_CONTROL = 'private, no-store'


def _clean_relative_path(path):
    """Validate a URL-captured media path and return its canonical form.

    Rejects everything that is not a plain relative file path beneath a
    media directory: empty paths, absolute paths, backslashes, NUL bytes,
    ``..``/``.`` segments, empty segments (trailing slash / double slash)
    and dotfiles.  Django has already percent-decoded the path, so encoded
    traversal (``%2e%2e%2f``) arrives here as plain ``../``.
    """
    if not path:
        raise Http404('Media file not found.')
    if '\\' in path or '\x00' in path:
        raise Http404('Media file not found.')
    if path.startswith('/'):
        raise Http404('Media file not found.')

    parts = path.split('/')
    for part in parts:
        if not part or part in ('.', '..') or part.startswith('.'):
            raise Http404('Media file not found.')
    return '/'.join(parts)


def _is_inside(directory, candidate):
    """True when ``candidate`` is a real path strictly beneath ``directory``."""
    return candidate != directory and candidate.startswith(directory + os.sep)


def _resolve_media_file(relative_path, directory):
    """Return the absolute path of an existing file inside one media directory.

    Four checks, in order:

    1. The directory entry named in the URL must not itself be a symlink.  A
       symlink from ``products/`` to ``gcash_proofs/`` would let a public URL
       serve private files, because ``realpath`` would resolve
       ``directory_root`` to the private directory and the containment check
       in step 3 would then pass.  Rejecting a symlinked directory root closes
       that attack before any path resolution occurs.

    2. The resolved candidate path must stay inside ``MEDIA_ROOT``.

    3. The resolved candidate path must stay inside the *specific* directory
       named in the URL (not just inside MEDIA_ROOT).

    4. The candidate must be a regular file; directories 404 to prevent
       directory listings.

    Because resolution (realpath) happens before the containment checks, a
    file-level symlink that escapes MEDIA_ROOT or bridges a public directory
    into a private one is also rejected.

    Raises ``Http404`` on any check failure or missing file.
    """
    root = os.path.realpath(str(settings.MEDIA_ROOT))

    # Step 1: reject a symlinked directory root.
    # os.path.islink uses lstat, so it sees the link itself, not its target.
    raw_dir = os.path.join(root, directory)
    if os.path.islink(raw_dir):
        raise Http404('Media file not found.')

    directory_root = os.path.realpath(raw_dir)
    candidate = os.path.realpath(os.path.join(root, *relative_path.split('/')))

    if not _is_inside(root, candidate):
        raise Http404('Media file not found.')
    if not _is_inside(directory_root, candidate):
        raise Http404('Media file not found.')
    if not os.path.isfile(candidate):
        raise Http404('Media file not found.')
    return candidate


def _user_can_view_gcash_proofs(user):
    """Cashiers and administrators only; kitchen staff and customers denied."""
    return (
        user.is_authenticated
        and (user.is_admin_user or user.is_cashier)
    )


def _private_storage_for(directory):
    """Return the storage backend that owns ``directory``.

    Reading the storage off the model field keeps the view free of
    backend-specific logic: whichever backend the models were configured with
    (authenticated Cloudinary or the local filesystem) is the one used to
    fetch the bytes.  The imports stay inside the function so this module can
    be imported while the URLconf loads.
    """
    if directory == 'gcash_proofs':
        from apps.orders.models import Order
        return Order._meta.get_field('gcash_proof').storage
    from apps.accounts.models import CustomUser
    return CustomUser._meta.get_field('profile_image').storage


def _serve(request, relative_path):
    """Serve a validated public file through Django's static helper."""
    return serve_static(
        request,
        relative_path,
        document_root=str(settings.MEDIA_ROOT),
    )


def _apply_headers(response, cache_control):
    response['Cache-Control'] = cache_control
    response['X-Content-Type-Options'] = 'nosniff'
    return response


def _private_404():
    """Return a 404 response with private cache headers.

    Private-media 404 responses are returned directly from the view (not
    raised as Http404 exceptions) so that Django's exception middleware cannot
    strip or replace the security headers before the response reaches the
    client.  The body is intentionally minimal and non-revealing.
    """
    return _apply_headers(
        HttpResponse(status=404, content_type='text/plain'),
        PRIVATE_CACHE_CONTROL,
    )


def _error_response(status, message):
    """Return a small, non-revealing error response for private media."""
    response = HttpResponse(message, status=status, content_type='text/plain')
    return _apply_headers(response, PRIVATE_CACHE_CONTROL)


@require_safe
def public_media(request, path):
    """Serve a public media file, or 404 for anything outside the allowlist."""
    relative_path = _clean_relative_path(path)
    directory = relative_path.split('/', 1)[0]
    if directory not in PUBLIC_MEDIA_DIRECTORIES:
        raise Http404('Media file not found.')
    _resolve_media_file(relative_path, directory)
    return _apply_headers(
        _serve(request, relative_path), PUBLIC_CACHE_CONTROL,
    )


@require_safe
def private_media(request, path):
    """Serve a private media file after authorizing the requesting user.

    Order of operations is deliberate and security-relevant:
    1. validate and normalize the path,
    2. identify the media category,
    3. check authentication and role authorization,
    4. only then touch the storage backend,
    5. stream the bytes back through Django.

    ``gcash_proofs/`` requires cashier/admin; ``profiles/`` requires any
    authenticated account.

    All 404 responses are returned directly (not raised) so that
    ``Cache-Control: private, no-store`` and ``X-Content-Type-Options: nosniff``
    survive Django's exception middleware unchanged.  Unauthorized callers and
    callers requesting a missing file receive identical 404 responses, so the
    existence of a private file cannot be inferred from the response.

    HEAD requests check existence and return metadata without fetching the
    image body.  A missing file returns 404 on HEAD just as it would on GET.
    """
    try:
        relative_path = _clean_relative_path(path)
    except Http404:
        return _private_404()

    directory = relative_path.split('/', 1)[0]

    if directory not in PRIVATE_MEDIA_DIRECTORIES:
        return _private_404()

    # ── Authorization happens before any storage access. ──────────────────
    if directory == 'gcash_proofs':
        if not _user_can_view_gcash_proofs(request.user):
            return _private_404()
    elif not request.user.is_authenticated:
        return _private_404()

    storage = _private_storage_for(directory)
    name = storage.storage_name(relative_path)

    if getattr(storage, 'serves_from_filesystem', False):
        # Local backend: resolve and validate the file path.
        # _resolve_media_file raises Http404 on any check failure, which we
        # catch here so the caller gets a properly headered 404 response.
        try:
            abs_path = _resolve_media_file(relative_path, directory)
        except Http404:
            return _private_404()

        guessed_type = (
            mimetypes.guess_type(relative_path)[0] or GENERIC_CONTENT_TYPE
        )
        if request.method == 'HEAD':
            # File exists (resolve succeeded); return metadata without body.
            file_size = os.path.getsize(abs_path)
            response = HttpResponse(content_type=guessed_type)
            response['Content-Length'] = str(file_size)
            return _apply_headers(response, PRIVATE_CACHE_CONTROL)

    else:
        guessed_type = (
            mimetypes.guess_type(relative_path)[0] or GENERIC_CONTENT_TYPE
        )
        if request.method == 'HEAD':
            # Cloudinary backend: use exists() to verify presence without
            # fetching the image body, then return metadata.
            try:
                found = storage.exists(name)
            except (PrivateMediaConfigurationError, PrivateMediaStorageError) as exc:
                # Only the exception class is logged: storage/Cloudinary
                # exception text can embed signed delivery URLs (and with them
                # the public ID and signature) or credential detail.
                logger.error(
                    'Private media HEAD check failed (%s, error=%s)',
                    directory, type(exc).__name__,
                )
                return _error_response(502, 'Private media is unavailable.')
            if not found:
                return _private_404()
            # Content-Length is not reliably available from exists(); omit it
            # rather than issuing a second HEAD request to Cloudinary.
            response = HttpResponse(content_type=guessed_type)
            return _apply_headers(response, PRIVATE_CACHE_CONTROL)

    try:
        file_object, content_type = storage.open_stream(name)
    except FileNotFoundError:
        return _private_404()
    except PrivateMediaConfigurationError:
        logger.error(
            'Private media storage is misconfigured (%s); check the Cloudinary '
            'authenticated-delivery setting and credentials.', directory,
        )
        return _error_response(500, 'Private media is unavailable.')
    except PrivateMediaStorageError as exc:
        # Log the exception class, never its message: upstream/transport
        # exception text can embed the signed delivery URL.
        logger.error(
            'Private media retrieval failed (%s, error=%s)',
            directory, type(exc).__name__,
        )
        return _error_response(502, 'Private media is unavailable.')

    return _apply_headers(
        FileResponse(file_object, content_type=content_type),
        PRIVATE_CACHE_CONTROL,
    )
