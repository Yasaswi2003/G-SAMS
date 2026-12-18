"""Database helpers for Neon transaction-pooled connections."""

from contextlib import contextmanager
import os

from django.db import connections, transaction


@contextmanager
def app_database_transaction(using='default'):
    """Keep app queries in one transaction with the application schema selected."""
    with transaction.atomic(using=using):
        if using == 'default' and os.environ.get('VERCEL') == '1':
            with connections[using].cursor() as cursor:
                cursor.execute('SET LOCAL search_path TO gsams_app, public')
        yield
