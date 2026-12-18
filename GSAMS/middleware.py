"""Middleware for app-schema use with Neon transaction pooling."""

import os

from .database import app_database_transaction


class VercelDatabaseSchemaMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response
        self.enabled = os.environ.get('VERCEL') == '1'

    def __call__(self, request):
        if not self.enabled:
            return self.get_response(request)
        with app_database_transaction():
            return self.get_response(request)
