"""Tests for the admin seed command and the dashboard password-change flow."""
import os
from unittest import mock

from django.test import TestCase, override_settings

from accounts.models import AdminUser

CREATED = 'passwords are hard'


@override_settings(
    PASSWORD_HASHERS=['django.contrib.auth.hashers.MD5PasswordHasher'],
)
class SeedAdminPasswordTests(TestCase):
    """`seed_admin` runs on every container start.

    It must not overwrite a password changed from the dashboard, otherwise the
    admin's change silently reverts on the next redeploy.
    """

    def _env(self, password='initial-secret'):
        return mock.patch.dict(
            os.environ,
            {
                'ADMIN_EMAIL': 'admin@example.com',
                'ADMIN_USERNAME': 'admin',
                'ADMIN_NAME': 'Admin',
                'ADMIN_PASSWORD': password,
            },
            clear=False,
        )

    def _run(self, **options):
        from django.core.management import call_command

        call_command('seed_admin', **options)

    def test_creates_admin_with_env_password(self):
        with self._env():
            self._run()

        user = AdminUser.objects.get(email='admin@example.com')
        self.assertTrue(user.check_password('initial-secret'))
        self.assertTrue(user.is_staff and user.is_superuser)

    def test_rerun_keeps_a_password_changed_from_the_dashboard(self):
        with self._env():
            self._run()

        user = AdminUser.objects.get(email='admin@example.com')
        user.set_password(CREATED)
        user.save()

        # A redeploy restarts the container, which runs seed_admin again.
        with self._env():
            self._run()

        user.refresh_from_db()
        self.assertTrue(user.check_password(CREATED))
        self.assertFalse(user.check_password('initial-secret'))

    def test_reset_password_flag_restores_the_env_password(self):
        with self._env():
            self._run()

        user = AdminUser.objects.get(email='admin@example.com')
        user.set_password(CREATED)
        user.save()

        with self._env():
            self._run(reset_password=True)

        user.refresh_from_db()
        self.assertTrue(user.check_password('initial-secret'))
