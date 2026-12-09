"""Single source of truth for "is Cloudinary media storage configured?".

Both ``kape_de_manubag.settings`` and ``kape_de_manubag.storage`` need to answer
the same question: are *all three* Cloudinary credentials present?  Keeping one
implementation means the public backend (``STORAGES['default']``) and the
private backend (``private_storage()``) can never disagree about which
environment they are running in -- a partial configuration always selects the
local filesystem for both.

This module is deliberately dependency-free: it imports neither Django nor any
third-party package, so ``settings.py`` can import it while the settings module
is still being built.  It also never logs or returns the configured values.
"""

#: Every one of these keys must be non-empty for Cloudinary to be used.
REQUIRED_CLOUDINARY_KEYS = ('CLOUD_NAME', 'API_KEY', 'API_SECRET')


def cloudinary_config_present(config):
    """Return True only when ``config`` holds all three Cloudinary values.

    ``config`` is the ``CLOUDINARY_STORAGE`` mapping (or ``None``).  Partial
    configuration -- one or two values set -- is *not* configured, matching the
    all-or-none rule enforced in ``settings.py``.
    """
    config = config or {}
    return all(config.get(key) for key in REQUIRED_CLOUDINARY_KEYS)
