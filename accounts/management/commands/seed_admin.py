import os

from django.core.management.base import BaseCommand

from accounts.models import AdminUser


class Command(BaseCommand):
    help = 'Create (or update) the admin/superuser from environment variables.'

    def add_arguments(self, parser):
        parser.add_argument(
            '--reset-password',
            action='store_true',
            help=(
                'Overwrite the password of an existing admin with ADMIN_PASSWORD. '
                'Without this flag the stored password is left alone, so a password '
                'changed from the dashboard survives redeploys.'
            ),
        )

    def handle(self, *args, **options):
        email = os.environ.get('ADMIN_EMAIL') or os.environ.get('SEED_ADMIN_EMAIL')
        username = os.environ.get('ADMIN_USERNAME') or os.environ.get('SEED_ADMIN_USERNAME')
        password = os.environ.get('ADMIN_PASSWORD') or os.environ.get('SEED_ADMIN_PASSWORD')
        name = os.environ.get('ADMIN_NAME') or os.environ.get('SEED_ADMIN_NAME') or 'Admin'

        if not email or not password:
            self.stdout.write(
                self.style.WARNING(
                    'ADMIN_EMAIL/ADMIN_PASSWORD not set. Skipping admin creation.'
                )
            )
            return

        user, created = AdminUser.objects.get_or_create(
            email__iexact=email,
            defaults={'email': email, 'username': username or email.split('@')[0],
                      'name': name, 'is_staff': True, 'is_superuser': True,
                      'is_admin_user': True},
        )

        if not created:
            user.email = email
            user.username = username or user.username
            user.name = name
            user.is_staff = True
            user.is_superuser = True
            user.is_admin_user = True

        # Only (re)set the password when the account is new or explicitly asked
        # for. The entrypoint runs this command on every container start, so
        # resetting unconditionally would silently undo every password change
        # made from the dashboard.
        reset_password = created or options.get('reset_password')
        if reset_password:
            user.set_password(password)
        user.save()

        if reset_password:
            self.stdout.write(
                self.style.SUCCESS(f'Admin ready: {email} ({"created" if created else "updated, password reset"})')
            )
        else:
            self.stdout.write(
                self.style.SUCCESS(
                    f'Admin ready: {email} (existing password kept — '
                    'pass --reset-password to restore ADMIN_PASSWORD)'
                )
            )
