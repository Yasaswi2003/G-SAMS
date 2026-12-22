import smtplib
import ssl

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError


class Command(BaseCommand):
    help = 'Test Gmail SMTP credentials and send a test message.'

    def add_arguments(self, parser):
        parser.add_argument('--to', required=True, help='Recipient email address.')

    def handle(self, *args, **options):
        recipient = options['to'].strip()
        if not settings.EMAIL_HOST_USER or not settings.EMAIL_HOST_PASSWORD:
            raise CommandError(
                'Email is not configured. Run: python manage.py configure_email --email <gmail-address>'
            )

        host = settings.EMAIL_HOST or 'smtp.gmail.com'
        stages = []
        try:
            attempts = (
                ('STARTTLS on port 587', lambda: smtplib.SMTP(host, 587, timeout=20)),
                ('SSL on port 465', lambda: smtplib.SMTP_SSL(host, 465, timeout=20, context=ssl.create_default_context())),
            )
            for label, connector in attempts:
                connection = None
                try:
                    connection = connector()
                    stages.append(f'{label}: connected')
                    connection.ehlo()
                    if isinstance(connection, smtplib.SMTP) and not isinstance(connection, smtplib.SMTP_SSL):
                        connection.starttls(context=ssl.create_default_context())
                        connection.ehlo()
                        stages.append(f'{label}: TLS succeeded')
                    stages.append(f'{label}: attempting Gmail login')
                    connection.login(settings.EMAIL_HOST_USER, settings.EMAIL_HOST_PASSWORD)
                    stages.append(f'{label}: login succeeded')
                    connection.sendmail(
                        settings.EMAIL_HOST_USER,
                        [recipient],
                        (
                            f'Subject: G-SAMS SMTP test\n'
                            f'To: {recipient}\n'
                            f'From: {settings.EMAIL_HOST_USER}\n\n'
                            f'This test message was sent successfully from G-SAMS.\n'
                        ).encode('utf-8'),
                    )
                    connection.quit()
                    self.stdout.write(self.style.SUCCESS(
                        f'Test email sent successfully to {recipient} using {label}.'
                    ))
                    return
                except Exception as exc:
                    stages.append(f'{label}: {type(exc).__name__}: {exc}')
                finally:
                    if connection:
                        try:
                            connection.close()
                        except Exception:
                            pass
        except Exception as exc:
            stages.append(f'test setup: {type(exc).__name__}: {exc}')
        raise CommandError('SMTP test failed.\n' + '\n'.join(stages))
