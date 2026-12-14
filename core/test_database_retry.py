import runpy
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from django.db import OperationalError, connections
from django.http import HttpResponse
from django.test import Client

from apps.categories.api.views import CategoriesView
from apps.company.api.views import CompanyView
from apps.products.api.views import ProductViewSet
from apps.promotions.api.views import CarouselCardViewSet, PromotionViewSet
from core import middleware


CATALOG_VIEWS = (
    ("/api/products/", ProductViewSet),
    ("/api/company/", CompanyView),
    ("/api/categories/", CategoriesView),
    ("/api/promotions/active/", PromotionViewSet),
    ("/api/carousel-cards/active/", CarouselCardViewSet),
)
PRODUCTS = CATALOG_VIEWS[0][0]
SYNTHETIC_DIAGNOSTIC = "synthetic-private-connection-detail"


@pytest.fixture
def catalog_client(settings):
    settings.MIDDLEWARE = [
        "core.middleware.DatabaseRetryMiddleware",
        *settings.MIDDLEWARE,
    ]
    settings.DEBUG = False
    return Client(raise_request_exception=False)


@pytest.fixture
def sleep(monkeypatch):
    sleep = Mock()
    monkeypatch.setattr(middleware, "time", SimpleNamespace(sleep=sleep), raising=False)
    return sleep


@pytest.mark.parametrize("method", ["GET", "HEAD"])
@pytest.mark.parametrize(("path", "view_class"), CATALOG_VIEWS)
def test_recovers_on_followup_read_without_blocking_the_worker(
    transactional_db, catalog_client, monkeypatch, sleep, path, view_class, method
):
    db_wrapper = connections["default"]
    real_ensure_connection = db_wrapper.ensure_connection
    real_dispatch = view_class.dispatch
    events = []
    unavailable = iter([True])

    def connect():
        events.append("connect")
        if next(unavailable, False):
            raise OperationalError(SYNTHETIC_DIAGNOSTIC)
        return real_ensure_connection()

    def dispatch(self, *args, **kwargs):
        events.append("dispatch")
        return real_dispatch(self, *args, **kwargs)

    monkeypatch.setattr(db_wrapper, "ensure_connection", connect)
    monkeypatch.setattr(view_class, "dispatch", dispatch)
    sleep.side_effect = lambda _: events.append("sleep")

    first = catalog_client.generic(method, path + "?page=1")
    assert first.status_code == 503, events
    assert first["Retry-After"] == "1"
    assert events == ["connect"]
    response = catalog_client.generic(method, path + "?page=1")

    assert response.status_code == 200, events
    assert events[:3] == ["connect", "connect", "dispatch"]
    assert events.count("dispatch") == 1
    sleep.assert_not_called()
    assert "Retry-After" not in response
    if method == "HEAD":
        assert response.content == b""
    else:
        assert response.json() in ([], {"count": 0, "next": None, "previous": None, "results": []})


@pytest.mark.parametrize("method", ["GET", "HEAD"])
def test_unavailable_catalog_stops_before_view(
    catalog_client, monkeypatch, sleep, caplog, method
):
    connect = Mock(side_effect=OperationalError(SYNTHETIC_DIAGNOSTIC))
    dispatch = Mock()
    real_dispatch = ProductViewSet.dispatch

    def track_dispatch(self, *args, **kwargs):
        dispatch()
        return real_dispatch(self, *args, **kwargs)

    monkeypatch.setattr(connections["default"], "ensure_connection", connect)
    monkeypatch.setattr(ProductViewSet, "dispatch", track_dispatch)

    response = catalog_client.generic(method, PRODUCTS)

    assert response.status_code == 503
    assert response["Retry-After"] == "1"
    assert response["Cache-Control"] == "no-store"
    connect.assert_called_once_with()
    sleep.assert_not_called()
    dispatch.assert_not_called()
    assert SYNTHETIC_DIAGNOSTIC not in response.content.decode()
    assert SYNTHETIC_DIAGNOSTIC not in caplog.text
    if method == "HEAD":
        assert response.content == b""
    else:
        assert response.json() == {"detail": "Catalog database temporarily unavailable."}


@pytest.mark.parametrize("failure", ["operational", "exception", "response"])
def test_failures_after_connection_are_not_retried(catalog_client, monkeypatch, sleep, failure):
    connect = Mock()
    dispatch = Mock()
    if failure == "response":
        dispatch.return_value = HttpResponse(status=500)
    elif failure == "operational":
        dispatch.side_effect = OperationalError("failure inside view")
    else:
        dispatch.side_effect = ValueError("failure inside view")
    monkeypatch.setattr(connections["default"], "ensure_connection", connect)
    monkeypatch.setattr(ProductViewSet, "dispatch", dispatch)

    response = catalog_client.get(PRODUCTS)

    assert response.status_code == 500
    assert "Retry-After" not in response
    dispatch.assert_called_once()
    connect.assert_called_once_with()
    sleep.assert_not_called()


@pytest.mark.parametrize(
    ("method", "path", "status"),
    [
        ("GET", "/api/promotions/", 401),
        ("HEAD", "/api/carousel-cards/", 401),
        ("GET", "/api/schema/", 401),
        ("GET", "/api/products", 301),
        ("GET", "/api/products/1/unknown/", 404),
        ("POST", PRODUCTS, 401),
        ("PATCH", "/api/company/1/", 401),
        ("PUT", PRODUCTS, 401),
        ("PATCH", PRODUCTS, 401),
        ("DELETE", PRODUCTS, 401),
        ("OPTIONS", PRODUCTS, 200),
    ],
)
def test_non_catalog_requests_do_not_wait(catalog_client, monkeypatch, sleep, method, path, status):
    connect = Mock(side_effect=OperationalError(SYNTHETIC_DIAGNOSTIC))
    monkeypatch.setattr(connections["default"], "ensure_connection", connect)

    response = catalog_client.generic(method, path)

    assert response.status_code == status
    assert "Retry-After" not in response
    sleep.assert_not_called()
    connect.assert_not_called()


def test_catalog_does_not_change_connection_options_for_other_requests(monkeypatch, settings):
    from django.test import RequestFactory

    wrapper = connections['default']
    before = wrapper.settings_dict
    monkeypatch.setitem(before, 'ENGINE', 'django.db.backends.postgresql')
    monkeypatch.setitem(before, 'OPTIONS', {'application_name': 'test', 'connect_timeout': 8})
    observed = []
    monkeypatch.setattr(wrapper, 'ensure_connection', lambda: observed.append(wrapper.settings_dict['OPTIONS'].copy()))
    gate = middleware.DatabaseRetryMiddleware(lambda request: None)
    gate.process_view(RequestFactory().get(PRODUCTS), None, (), {})
    assert observed == [{'application_name': 'test', 'connect_timeout': 2}]
    assert wrapper.settings_dict is before and before['OPTIONS']['connect_timeout'] == 8


def test_production_preserves_global_postgresql_connection_timeout(settings, monkeypatch):
    # Import the real settings with synthetic values only; never open this DB.
    import core.settings as base_settings

    monkeypatch.setattr(base_settings, "MIDDLEWARE", list(settings.MIDDLEWARE))
    monkeypatch.setenv("SECRET_KEY", "isolated-catalog-test-only")
    monkeypatch.setenv(
        "DATABASE_URL",
        "postgresql://127.0.0.1/catalog?connect_timeout=0&application_name=catalog-test",
    )

    production = runpy.run_module("core.production")
    database = production["DATABASES"]["default"]

    assert "core.middleware.DatabaseRetryMiddleware" in production["MIDDLEWARE"]
    assert int(database["OPTIONS"]["connect_timeout"]) == 0
    assert database["OPTIONS"]["application_name"] == "catalog-test"
    assert database["CONN_HEALTH_CHECKS"] is True
