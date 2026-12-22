"""Focused tests for the Phase 7B-1 production configuration hardening.

These tests load ``kape_de_manubag/settings.py`` and ``gunicorn.conf.py``
directly from disk with a controlled environment. ``dotenv.load_dotenv`` is
stubbed during the load so the real ``.env`` file is never read.

No database is created, opened, or modified: every test is a
``SimpleTestCase`` and only inspects the settings dictionaries produced at
import time.
"""
import contextlib
import importlib.util
import os
import shlex
import sys
import types
import uuid
from pathlib import Path
from unittest import mock

from django.core.exceptions import ImproperlyConfigured
from django.test import SimpleTestCase

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SETTINGS_PATH = PROJECT_ROOT / 'kape_de_manubag' / 'settings.py'
GUNICORN_PATH = PROJECT_ROOT / 'gunicorn.conf.py'
RENDER_PATH = PROJECT_ROOT / 'render.yaml'
# The tracked test-settings module. The root-level ``test_settings.py`` shim
# is a local, gitignored convenience file, so nothing here may depend on it.
TEST_SETTINGS_PATH = PROJECT_ROOT / 'kape_de_manubag' / 'test_settings.py'

# Settings modules that apply the test-only staticfiles override. The
# tracked module and the optional root shim both do.
TEST_SETTINGS_MODULES = {
    'test_settings',
    'kape_de_manubag.test_settings',
}

# The staticfiles backend each settings module declares. The test settings
# deliberately swap WhiteNoise's manifest backend (it needs a collectstatic
# manifest) for Django's plain storage; the project settings keep WhiteNoise.
PROJECT_STATICFILES_BACKEND = (
    'whitenoise.storage.CompressedManifestStaticFilesStorage'
)
TEST_STATICFILES_BACKEND = 'django.contrib.staticfiles.storage.StaticFilesStorage'

_MISSING = object()

# Environment names that influence the modules under test. They are removed
# (and restored) around every load so results never depend on the shell.
_ENV_KEYS = (
    'DEBUG',
    'SECRET_KEY',
    'ALLOWED_HOSTS',
    'CSRF_TRUSTED_ORIGINS',
    'DATABASE_URL',
    'SQLITE_PATH',
    'ALLOW_SQLITE_IN_PRODUCTION',
    'LOG_TO_STDOUT',
    'STATIC_ROOT',
    'CLOUDINARY_CLOUD_NAME',
    'CLOUDINARY_API_KEY',
    'CLOUDINARY_API_SECRET',
    'RENDER',
    'AUTH_IP_FALLBACK',
    'TRUSTED_CLIENT_IP_HEADER',
    'GUNICORN_TIMEOUT',
    'WEB_CONCURRENCY',
    'PORT',
)

_PROD_ENV = {
    'DEBUG': 'False',
    'SECRET_KEY': 'settings-test-key-not-used-for-anything-real',
    'ALLOWED_HOSTS': 'example.com',
    # Avoid creating/opening log files while importing production settings;
    # stdout mode is also the correct container configuration.
    'LOG_TO_STDOUT': '1',
}

# Production environments that need a valid database choice before the module
# can finish importing (used by the logging tests, which are not about the
# database guard).
_PROD_SQLITE_ENV = {**_PROD_ENV, 'ALLOW_SQLITE_IN_PRODUCTION': '1'}


@contextlib.contextmanager
def _environment(values):
    """Temporarily replace the configuration-related environment variables."""
    previous = {}
    for key in set(values) | set(_ENV_KEYS):
        previous[key] = os.environ.pop(key, _MISSING)
    try:
        os.environ.update({key: str(value) for key, value in values.items()})
        yield
    finally:
        for key in set(values) | set(_ENV_KEYS):
            os.environ.pop(key, None)
        for key, value in previous.items():
            if value is not _MISSING:
                os.environ[key] = value


def _fake_dotenv():
    """A dotenv module whose ``load_dotenv`` never reads a real file."""
    module = types.ModuleType('dotenv')
    module.load_dotenv = lambda *args, **kwargs: None
    return module


def _load_settings(env, patch_log_dir=False):
    """Execute settings.py under ``env`` and return the module object."""
    module_name = f'kdm_settings_probe_{uuid.uuid4().hex}'
    spec = importlib.util.spec_from_file_location(module_name, SETTINGS_PATH)
    module = importlib.util.module_from_spec(spec)
    contexts = [
        _environment(env),
        mock.patch.dict(sys.modules, {'dotenv': _fake_dotenv()}),
    ]
    if patch_log_dir:
        # Production file logging calls LOG_DIR.mkdir() at import time; keep
        # the test filesystem untouched.
        contexts.append(mock.patch.object(Path, 'mkdir', autospec=True))
    with contextlib.ExitStack() as stack:
        for context in contexts:
            stack.enter_context(context)
        spec.loader.exec_module(module)
    return module


def _load_gunicorn(env):
    module_name = f'kdm_gunicorn_probe_{uuid.uuid4().hex}'
    spec = importlib.util.spec_from_file_location(module_name, GUNICORN_PATH)
    module = importlib.util.module_from_spec(spec)
    with _environment(env):
        spec.loader.exec_module(module)
    return module


def _load_test_settings(env):
    """Execute the tracked ``kape_de_manubag/test_settings.py`` module.

    The module assigns a NEW ``STORAGES`` dict after the wildcard import
    rather than mutating the imported one, so executing it cannot corrupt
    the settings module the test runner is using. Nothing here touches the
    gitignored root-level shim, so a clean clone works without it.
    """
    module_name = f'kdm_test_settings_probe_{uuid.uuid4().hex}'
    spec = importlib.util.spec_from_file_location(module_name, TEST_SETTINGS_PATH)
    module = importlib.util.module_from_spec(spec)
    with _environment(env), \
            mock.patch.dict(sys.modules, {'dotenv': _fake_dotenv()}):
        spec.loader.exec_module(module)
    return module


def _render_start_commands():
    """Return every ``startCommand`` scalar declared in render.yaml.

    Parsed as text because PyYAML is not a project dependency and this test
    only needs one flat scalar. A quoted value keeps its inner text; the
    surrounding quotes are removed.
    """
    commands = []
    for line in RENDER_PATH.read_text(encoding='utf-8').splitlines():
        stripped = line.lstrip()
        if not stripped.startswith('startCommand:'):
            continue
        value = stripped.split(':', 1)[1].strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ('\"', "'"):
            value = value[1:-1]
        commands.append(value)
    return commands


class DatabaseSelectionTests(SimpleTestCase):
    """Rules A-E from the Phase 7B-1 brief."""

    def test_development_defaults_to_existing_sqlite_path(self):
        settings = _load_settings({'DEBUG': 'True'})
        default = settings.DATABASES['default']
        self.assertEqual(default['ENGINE'], 'django.db.backends.sqlite3')
        self.assertEqual(Path(default['NAME']), PROJECT_ROOT / 'db.sqlite3')
        self.assertEqual(default['OPTIONS'], {'timeout': 20})

    def test_development_honors_sqlite_path(self):
        custom = str(PROJECT_ROOT / 'tmp' / 'custom-dev.sqlite3')
        settings = _load_settings({'DEBUG': 'True', 'SQLITE_PATH': custom})
        self.assertEqual(settings.DATABASES['default']['NAME'], custom)

    def test_production_with_database_url_selects_postgresql(self):
        settings = _load_settings({
            **_PROD_ENV,
            'DATABASE_URL': 'postgresql://user:password@localhost:5432/kdm',
        })
        default = settings.DATABASES['default']
        self.assertEqual(default['ENGINE'], 'django.db.backends.postgresql')
        self.assertEqual(default['NAME'], 'kdm')
        self.assertEqual(default['CONN_MAX_AGE'], 600)

    def test_production_without_database_url_fails_closed(self):
        with self.assertRaises(ImproperlyConfigured) as caught:
            _load_settings(_PROD_ENV)
        self.assertIn('ALLOW_SQLITE_IN_PRODUCTION', str(caught.exception))

    def test_production_sqlite_opt_in_works_when_explicit(self):
        settings = _load_settings({
            **_PROD_ENV,
            'ALLOW_SQLITE_IN_PRODUCTION': '1',
        })
        default = settings.DATABASES['default']
        self.assertEqual(default['ENGINE'], 'django.db.backends.sqlite3')
        self.assertEqual(Path(default['NAME']), PROJECT_ROOT / 'db.sqlite3')

    def test_sqlite_path_does_not_authorize_production(self):
        with self.assertRaises(ImproperlyConfigured):
            _load_settings({
                **_PROD_ENV,
                'SQLITE_PATH': str(PROJECT_ROOT / 'tmp' / 'prod.sqlite3'),
            })

    def test_ambiguous_database_url_and_sqlite_opt_in_is_rejected(self):
        with self.assertRaises(ImproperlyConfigured) as caught:
            _load_settings({
                **_PROD_ENV,
                'DATABASE_URL': 'postgresql://user:password@localhost:5432/kdm',
                'ALLOW_SQLITE_IN_PRODUCTION': 'true',
            })
        self.assertIn('ambiguous', str(caught.exception).lower())

    def test_falsey_opt_in_values_do_not_enable_sqlite_production(self):
        for value in ('0', 'false', 'False', 'no', 'off', '', '   '):
            with self.subTest(value=repr(value)):
                with self.assertRaises(ImproperlyConfigured):
                    _load_settings({
                        **_PROD_ENV,
                        'ALLOW_SQLITE_IN_PRODUCTION': value,
                    })

    def test_opt_in_value_is_stripped_and_case_insensitive(self):
        for value in (' 1 ', 'TRUE', 'Yes', 'on', 'y'):
            with self.subTest(value=repr(value)):
                settings = _load_settings({
                    **_PROD_ENV,
                    'ALLOW_SQLITE_IN_PRODUCTION': value,
                })
                self.assertEqual(
                    settings.DATABASES['default']['ENGINE'],
                    'django.db.backends.sqlite3',
                )

    def test_existing_test_settings_remain_compatible(self):
        from django.conf import settings as django_settings

        self.assertIn('default', django_settings.DATABASES)
        # The ACTIVE settings module decides the staticfiles backend:
        # test_settings.py deliberately replaces the WhiteNoise manifest
        # backend (tests do not run collectstatic). Assert the backend the
        # active module declares, so the check stays strict under either
        # runner instead of encoding one runner's configuration.
        active_module = getattr(django_settings, 'SETTINGS_MODULE', '') or ''
        expected = (
            TEST_STATICFILES_BACKEND
            if active_module in TEST_SETTINGS_MODULES
            else PROJECT_STATICFILES_BACKEND
        )
        self.assertEqual(
            django_settings.STORAGES['staticfiles']['BACKEND'], expected,
        )
        self.assertIsInstance(django_settings.DEBUG, bool)

    def test_project_settings_use_whitenoise_static_files(self):
        settings = _load_settings(_PROD_SQLITE_ENV)
        self.assertEqual(
            settings.STORAGES['staticfiles']['BACKEND'],
            PROJECT_STATICFILES_BACKEND,
        )

    def test_tracked_test_settings_override_only_the_staticfiles_backend(self):
        self.assertTrue(
            TEST_SETTINGS_PATH.is_file(),
            'the tracked test-settings module must be committed',
        )
        test_settings = _load_test_settings(_PROD_SQLITE_ENV)
        project_settings = _load_settings(_PROD_SQLITE_ENV)

        self.assertEqual(
            test_settings.STORAGES['staticfiles']['BACKEND'],
            TEST_STATICFILES_BACKEND,
        )
        # The override is limited to staticfiles: nothing else diverges.
        self.assertEqual(
            test_settings.STORAGES['default']['BACKEND'],
            project_settings.STORAGES['default']['BACKEND'],
        )


class LoggingConfigurationTests(SimpleTestCase):
    def _assert_no_file_handlers(self, settings):
        handlers = settings.LOGGING['handlers']
        self.assertEqual(set(handlers), {'console'})
        for handler in handlers.values():
            self.assertEqual(handler['class'], 'logging.StreamHandler')
            self.assertNotIn('filename', handler)

    def _assert_unique_handler_references(self, settings):
        handlers = settings.LOGGING['handlers']
        for logger_name, logger in settings.LOGGING['loggers'].items():
            with self.subTest(logger=logger_name):
                self.assertEqual(
                    len(logger['handlers']), len(set(logger['handlers']))
                )
                self.assertTrue(set(logger['handlers']) <= set(handlers))
        root = settings.LOGGING.get('root')
        if root is not None:
            self.assertEqual(len(root['handlers']), len(set(root['handlers'])))
            self.assertTrue(set(root['handlers']) <= set(handlers))

    def test_stdout_mode_has_no_file_handlers(self):
        settings = _load_settings(_PROD_SQLITE_ENV)
        self.assertNotIn('info_file', settings.LOGGING['handlers'])
        self._assert_no_file_handlers(settings)
        self._assert_unique_handler_references(settings)
        self.assertEqual(
            settings.LOGGING['loggers']['django']['level'], 'INFO'
        )
        self.assertEqual(settings.LOGGING['root']['level'], 'WARNING')

    def test_stdout_mode_wins_in_development_without_duplicates(self):
        settings = _load_settings({'DEBUG': 'True', 'LOG_TO_STDOUT': '1'})
        self._assert_no_file_handlers(settings)
        self._assert_unique_handler_references(settings)

    def test_development_logging_is_unchanged_when_disabled(self):
        settings = _load_settings({'DEBUG': 'True'})
        handlers = settings.LOGGING['handlers']
        self.assertEqual(set(handlers), {'console', 'server_console'})
        for handler in handlers.values():
            self.assertNotIn('filename', handler)
        self._assert_unique_handler_references(settings)

    def test_production_file_logging_is_preserved_when_disabled(self):
        settings = _load_settings(
            {**_PROD_SQLITE_ENV, 'LOG_TO_STDOUT': '0'},
            patch_log_dir=True,
        )
        handlers = settings.LOGGING['handlers']
        self.assertTrue(
            {'info_file', 'warning_file', 'error_file'} <= set(handlers)
        )
        for name in ('info_file', 'warning_file', 'error_file'):
            self.assertIn('filename', handlers[name])
        self._assert_unique_handler_references(settings)


class StaticFilesAndProxyHeaderTests(SimpleTestCase):
    def test_default_static_root_is_project_staticfiles(self):
        settings = _load_settings({'DEBUG': 'True'})
        self.assertEqual(Path(settings.STATIC_ROOT), PROJECT_ROOT / 'staticfiles')

    def test_custom_static_root_is_respected(self):
        settings = _load_settings({
            'DEBUG': 'True',
            'STATIC_ROOT': '/app/runtime/staticfiles',
        })
        self.assertEqual(Path(settings.STATIC_ROOT), Path('/app/runtime/staticfiles'))

    def test_production_configures_proxy_ssl_header(self):
        settings = _load_settings(_PROD_SQLITE_ENV)
        self.assertEqual(
            settings.SECURE_PROXY_SSL_HEADER,
            ('HTTP_X_FORWARDED_PROTO', 'https'),
        )

    def test_development_does_not_configure_proxy_ssl_header(self):
        # The module itself never sets the setting outside production, so
        # Django's global default (None) applies.
        settings = _load_settings({'DEBUG': 'True'})
        self.assertFalse(hasattr(settings, 'SECURE_PROXY_SSL_HEADER'))


class AuthIpFallbackSettingsTests(SimpleTestCase):
    """AUTH_IP_FALLBACK defaults and validation for auth limiters."""

    _CLOUDINARY_ENV = {
        'CLOUDINARY_CLOUD_NAME': 'test-cloud-name',
        'CLOUDINARY_API_KEY': 'test-api-key',
        'CLOUDINARY_API_SECRET': 'test-api-secret',
    }

    def test_render_production_default_is_disabled(self):
        settings = _load_settings({
            **_PROD_SQLITE_ENV,
            'RENDER': 'true',
            **self._CLOUDINARY_ENV,
        })
        self.assertEqual(settings.AUTH_IP_FALLBACK, 'disabled')

    def test_non_render_production_default_is_remote_addr(self):
        settings = _load_settings(_PROD_SQLITE_ENV)
        self.assertEqual(settings.AUTH_IP_FALLBACK, 'remote_addr')

    def test_development_default_is_remote_addr(self):
        settings = _load_settings({'DEBUG': 'True'})
        self.assertEqual(settings.AUTH_IP_FALLBACK, 'remote_addr')

    def test_explicit_disabled_works_everywhere(self):
        for env in (
            {'DEBUG': 'True', 'AUTH_IP_FALLBACK': 'disabled'},
            {
                **_PROD_SQLITE_ENV,
                'RENDER': 'true',
                'AUTH_IP_FALLBACK': 'disabled',
                **self._CLOUDINARY_ENV,
            },
        ):
            with self.subTest(env=env):
                settings = _load_settings(env)
                self.assertEqual(settings.AUTH_IP_FALLBACK, 'disabled')

    def test_explicit_remote_addr_on_render_production_raises(self):
        with self.assertRaises(ImproperlyConfigured):
            _load_settings({
                **_PROD_SQLITE_ENV,
                'RENDER': 'true',
                'AUTH_IP_FALLBACK': 'remote_addr',
                **self._CLOUDINARY_ENV,
            })

    def test_explicit_auto_resolves_by_environment(self):
        render_settings = _load_settings({
            **_PROD_SQLITE_ENV,
            'RENDER': 'true',
            'AUTH_IP_FALLBACK': 'auto',
            **self._CLOUDINARY_ENV,
        })
        self.assertEqual(render_settings.AUTH_IP_FALLBACK, 'disabled')
        local_settings = _load_settings({
            **_PROD_SQLITE_ENV,
            'AUTH_IP_FALLBACK': 'auto',
        })
        self.assertEqual(local_settings.AUTH_IP_FALLBACK, 'remote_addr')

    def test_invalid_auth_ip_fallback_raises(self):
        with self.assertRaises(ImproperlyConfigured):
            _load_settings({
                'DEBUG': 'True', 'AUTH_IP_FALLBACK': 'make_it_up',
            })

    def test_unsafe_trusted_client_ip_header_still_rejected(self):
        for header in ('X-Forwarded-For', 'Forwarded', 'X-Real-IP'):
            with self.subTest(header=header):
                with self.assertRaises(ImproperlyConfigured):
                    _load_settings({
                        'DEBUG': 'True',
                        'TRUSTED_CLIENT_IP_HEADER': header,
                    })

    def test_allowlisted_trusted_header_is_accepted(self):
        settings = _load_settings({
            'DEBUG': 'True',
            'TRUSTED_CLIENT_IP_HEADER': 'CF-Connecting-IP',
        })
        self.assertEqual(
            settings.TRUSTED_CLIENT_IP_HEADER, 'CF-Connecting-IP',
        )


class CloudinaryStorageConfigurationTests(SimpleTestCase):
    """Cloudinary must be all-or-none in production; local storage is allowed.

    Media storage selection happens at settings import time, so each case
    loads settings.py under a controlled environment. No credentials are
    printed or sent anywhere; the values below are obvious test strings.
    """

    _VALUES = {
        'CLOUDINARY_CLOUD_NAME': 'test-cloud-name',
        'CLOUDINARY_API_KEY': 'test-api-key',
        'CLOUDINARY_API_SECRET': 'test-api-secret',
    }
    _CLOUDINARY_BACKEND = 'cloudinary_storage.storage.MediaCloudinaryStorage'
    _LOCAL_BACKEND = 'django.core.files.storage.FileSystemStorage'

    def _backend(self, settings):
        return settings.STORAGES['default']['BACKEND']

    def test_complete_configuration_uses_cloudinary_in_production(self):
        settings = _load_settings({**_PROD_SQLITE_ENV, **self._VALUES})
        self.assertEqual(self._backend(settings), self._CLOUDINARY_BACKEND)

    def test_complete_configuration_uses_cloudinary_in_development(self):
        settings = _load_settings({**self._VALUES, 'DEBUG': 'True'})
        self.assertEqual(self._backend(settings), self._CLOUDINARY_BACKEND)

    def test_absent_configuration_keeps_local_storage_in_production(self):
        # Deliberate: the office Docker deployment persists media on the
        # ./media bind mount. The settings module cannot detect an ephemeral
        # host, so all-absent is treated as a supported local-storage choice.
        settings = _load_settings(_PROD_SQLITE_ENV)
        self.assertEqual(self._backend(settings), self._LOCAL_BACKEND)

    def test_partial_configuration_fails_in_production(self):
        for missing in self._VALUES:
            with self.subTest(missing=missing):
                env = {**_PROD_SQLITE_ENV, **self._VALUES}
                env.pop(missing)
                with self.assertRaises(ImproperlyConfigured) as caught:
                    _load_settings(env)
                message = str(caught.exception)
                self.assertIn('Cloudinary', message)
                self.assertIn('partially configured', message)
                # Never echo a configured value into the error text.
                for value in self._VALUES.values():
                    self.assertNotIn(value, message)

    def test_partial_configuration_falls_back_to_local_in_development(self):
        settings = _load_settings({
            'DEBUG': 'True',
            'CLOUDINARY_CLOUD_NAME': 'dev-only-cloud',
        })
        self.assertEqual(self._backend(settings), self._LOCAL_BACKEND)

    # ── Render-specific all-or-none guard ────────────────────────────────

    def test_render_production_without_cloudinary_fails(self):
        env = {**_PROD_SQLITE_ENV, 'RENDER': 'true'}
        with self.assertRaises(ImproperlyConfigured) as caught:
            _load_settings(env)
        message = str(caught.exception)
        self.assertIn('Render', message)
        self.assertIn('ephemeral', message)
        self.assertNotIn('test-cloud-name', message)

    def test_render_production_with_partial_cloudinary_fails(self):
        env = {
            **_PROD_SQLITE_ENV,
            'RENDER': 'true',
            'CLOUDINARY_CLOUD_NAME': 'test-cloud-name',
        }
        with self.assertRaises(ImproperlyConfigured) as caught:
            _load_settings(env)
        message = str(caught.exception)
        self.assertIn('partially configured', message)
        for value in self._VALUES.values():
            self.assertNotIn(value, message)

    def test_render_production_with_complete_cloudinary_uses_cloudinary(self):
        settings = _load_settings({
            **_PROD_SQLITE_ENV,
            'RENDER': 'true',
            **self._VALUES,
        })
        self.assertEqual(self._backend(settings), self._CLOUDINARY_BACKEND)

    def test_non_render_production_without_cloudinary_stays_local(self):
        settings = _load_settings(_PROD_SQLITE_ENV)
        self.assertEqual(self._backend(settings), self._LOCAL_BACKEND)

    def test_render_marker_does_not_change_development_behavior(self):
        settings = _load_settings({'DEBUG': 'True', 'RENDER': 'true'})
        self.assertEqual(self._backend(settings), self._LOCAL_BACKEND)


class GunicornConfigurationTests(SimpleTestCase):
    def test_defaults_are_preserved_except_timeout(self):
        config = _load_gunicorn({})
        self.assertEqual(config.worker_class, 'gthread')
        self.assertEqual(config.threads, 4)
        self.assertEqual(config.workers, 1)
        self.assertEqual(config.timeout, 120)
        self.assertEqual(config.keepalive, 5)
        self.assertEqual(config.bind, '0.0.0.0:10000')
        self.assertEqual(config.accesslog, '-')
        self.assertEqual(config.errorlog, '-')

    def test_access_log_format_omits_token_bearing_atoms(self):
        config = _load_gunicorn({})
        for atom in ('%(r)s', '%(U)s', '%(q)s', '%(f)s', '%(a)s'):
            self.assertNotIn(atom, config.access_log_format)
        # Non-sensitive diagnostics remain available.
        for atom in ('%(h)s', '%(t)s', '%(m)s', '%(s)s', '%(b)s', '%(L)s'):
            self.assertIn(atom, config.access_log_format)

    def test_environment_overrides_are_honored(self):
        config = _load_gunicorn({
            'GUNICORN_TIMEOUT': '45',
            'WEB_CONCURRENCY': '3',
            'PORT': '8000',
        })
        self.assertEqual(config.timeout, 45)
        self.assertEqual(config.workers, 3)
        self.assertEqual(config.bind, '0.0.0.0:8000')


class RenderStartCommandTests(SimpleTestCase):
    """Guards the hardened Gunicorn configuration used by Render.

    ``render.yaml`` must keep loading ``gunicorn.conf.py`` through ``--config``.
    Without that flag Gunicorn falls back to its default access-log format,
    which records the request line (and therefore the customer tracking token
    embedded in tracker/receipt URLs). These tests read the committed files
    only: no Render account, network access, or database is involved.
    """

    def _command(self, commands):
        self.assertEqual(
            len(commands), 1,
            'render.yaml must declare exactly one startCommand',
        )
        command = commands[0]
        self.assertTrue(command, 'startCommand must not be empty')
        return command

    def test_render_yaml_declares_a_start_command(self):
        self.assertTrue(RENDER_PATH.is_file(), f'missing {RENDER_PATH.name}')
        self._command(_render_start_commands())

    def test_start_command_invokes_gunicorn(self):
        argv = shlex.split(self._command(_render_start_commands()))
        self.assertEqual(argv[0], 'gunicorn')

    def test_start_command_loads_the_gunicorn_config_file(self):
        argv = shlex.split(self._command(_render_start_commands()))
        self.assertIn('--config', argv)
        self.assertEqual(argv[argv.index('--config') + 1], 'gunicorn.conf.py')

    def test_start_command_targets_the_wsgi_application(self):
        argv = shlex.split(self._command(_render_start_commands()))
        self.assertIn('kape_de_manubag.wsgi:application', argv)

    def test_access_log_format_omits_path_and_query_atoms(self):
        # The format the Render service actually uses (loaded from the same
        # file the start command points at).
        config = _load_gunicorn({'PORT': '10000'})
        self.assertTrue(config.access_log_format)
        for atom in ('%(r)s', '%(U)s', '%(q)s'):
            self.assertNotIn(atom, config.access_log_format)
