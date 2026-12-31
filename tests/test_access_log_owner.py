"""The access log names the owner of the API key a request used."""
import hashlib
import unittest
from unittest.mock import patch

from api_test_base import ALL_SCOPES, ApiTestBase, get_test_app

KEY_OWNER_ENVIRON = 'wynnventory.key_owner'


class _Atoms(dict):
    """Gunicorn writes "-" for an atom it does not have. Its own class cannot
    be imported on Windows, where developers run these tests too."""

    def __missing__(self, _name):
        return '-'


def _log_line(environ):
    """The line gunicorn would write, with only the environ atoms filled in."""
    from modules import gunicorn_config
    atoms = {f'{{{name.lower()}}}e': value for name, value in environ.items()}
    return gunicorn_config.access_log_format % _Atoms(atoms)


class TestAccessLogOwner(ApiTestBase):
    def _environ(self, path, token=None):
        """The environ the server handed to the app, as gunicorn logs it."""
        seen = []
        app = get_test_app()
        inner = app.wsgi_app

        def spy(environ, start_response):
            seen.append(environ)
            return inner(environ, start_response)

        with patch.object(app, 'wsgi_app', spy):
            self.request('GET', path, token=token)
        return seen[0]

    def test_owner_is_logged_for_v1_and_v2_but_never_the_key(self):
        self.add_key('secret-token', scopes=ALL_SCOPES, owner='Some App')
        for path in ('/api/lootpool/current', '/api/v2/status'):
            with self.subTest(path=path):
                environ = self._environ(path, token='secret-token')
                self.assertEqual(environ[KEY_OWNER_ENVIRON], 'Some App')
                line = _log_line(environ)
                self.assertTrue(line.endswith(' key_owner="Some App"'), line)
                self.assertNotIn('secret-token', line)
                self.assertNotIn(hashlib.sha256(b'secret-token').hexdigest(), line)

    def test_requests_without_a_key_log_a_dash(self):
        environ = self._environ('/')
        self.assertNotIn(KEY_OWNER_ENVIRON, environ)
        self.assertTrue(_log_line(environ).endswith(' key_owner="-"'))

    def test_owner_cannot_forge_log_lines(self):
        from modules.auth import _log_safe
        self.assertEqual(_log_safe('a"\r\nb'), 'a???b')
        self.assertEqual(len(_log_safe('x' * 500)), 80)


if __name__ == '__main__':
    unittest.main()
