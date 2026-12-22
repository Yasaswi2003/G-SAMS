import getpass
import json
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError


class Command(BaseCommand):
    help = 'Securely store the Gmail account and app password in the ignored local configuration.'

    def add_arguments(self, parser):
        parser.add_argument('--email', help='Gmail address used as the sender.')

    def handle(self, *args, **options):
        email = (options.get('email') or '').strip()
        if not email:
            raise CommandError('Provide --email <gmail-address>.')
        if not email.lower().endswith('@gmail.com'):
            raise CommandError('Use a Gmail address for GSAMS_EMAIL_HOST_USER.')

        app_password = getpass.getpass('Gmail app password (hidden): ').strip()
        app_password = ''.join(app_password.split())
        if not app_password:
            raise CommandError('The app password cannot be empty.')

        path = Path(settings.BASE_DIR) / '.gsams-local.json'
        try:
            local = json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}
            if not isinstance(local, dict):
                raise CommandError('The local settings file must contain a JSON object.')
            local['EMAIL_HOST_USER'] = email
            local['EMAIL_HOST_PASSWORD'] = app_password
            temporary = path.with_suffix(path.suffix + '.tmp')
            temporary.write_text(json.dumps(local, indent=2) + '\n', encoding='utf-8')
            temporary.replace(path)
        except CommandError:
            raise
        except Exception as exc:
            raise CommandError(f'Could not save email settings: {exc}') from exc

        self.stdout.write(self.style.SUCCESS(
            'Email settings saved to the ignored .gsams-local.json file.'
        ))
