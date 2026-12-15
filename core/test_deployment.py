import runpy
import secrets
from pathlib import Path
from unittest.mock import patch

import pytest
from django.core.exceptions import ImproperlyConfigured
from django.db import OperationalError
from django.test import Client


@pytest.fixture
def production(monkeypatch, settings):
    import core.settings as base

    monkeypatch.setattr(base, 'MIDDLEWARE', list(settings.MIDDLEWARE))
    monkeypatch.setenv('DATABASE_URL', 'postgresql://127.0.0.1/synthetic')
    monkeypatch.setenv('SECRET_KEY', secrets.token_urlsafe(50))
    monkeypatch.setenv('ALLOWED_HOSTS', 'testserver')
    return lambda: runpy.run_module('core.production')


def test_production_does_not_fall_back_to_sqlite(production, monkeypatch):
    monkeypatch.delenv('DATABASE_URL')
    with pytest.raises(ImproperlyConfigured, match='DATABASE_URL'):
        production()
    monkeypatch.setenv('DATABASE_URL', 'sqlite:///:memory:')
    with pytest.raises(ImproperlyConfigured, match='DATABASE_URL'):
        production()


def test_probe_avoids_redirect_but_public_routes_keep_https(production, settings, db):
    config = production()
    settings.ALLOWED_HOSTS = config['ALLOWED_HOSTS']
    settings.SECURE_SSL_REDIRECT = config['SECURE_SSL_REDIRECT']
    settings.SECURE_REDIRECT_EXEMPT = config.get('SECURE_REDIRECT_EXEMPT', [])
    settings.DEBUG = False
    probe = Client(HTTP_HOST='healthcheck.railway.app')
    response = probe.get('/health/')
    assert response.status_code == 200 and response.json() == {'status': 'ok'}
    assert probe.head('/health/').status_code == 200
    assert probe.post('/health/').status_code == 405
    assert Client().get('/api/products/').status_code == 301
    assert Client().get('/health/extra').status_code == 301
    assert Client(HTTP_HOST='unknown.invalid').get('/health/').status_code == 400


def test_probe_error_remains_private():
    with patch('core.views.connection.cursor', side_effect=OperationalError('private-driver-details')):
        response = Client().get('/health/', secure=True)
    assert response.status_code == 503
    assert response.json() == {'status': 'error'}
    assert b'private-driver-details' not in response.content
    assert 'no-store' in response['Cache-Control']


def test_docker_binds_to_the_platform_port():
    dockerfile = Path(__file__).resolve().parents[1] / 'Dockerfile'
    assert '--bind 0.0.0.0:${PORT:-8000}' in dockerfile.read_text()
