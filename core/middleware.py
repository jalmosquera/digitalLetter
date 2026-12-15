from django.db import OperationalError, connections
from django.http import JsonResponse


class DatabaseRetryMiddleware:
    """Tell the browser to retry an unavailable catalog, without sleeping in Gunicorn."""

    CATALOG_PATHS = frozenset({
        "/api/products/",
        "/api/categories/",
        "/api/company/",
        "/api/promotions/active/",
        "/api/carousel-cards/active/",
    })

    RETRY_DELAY = 1  # seconds

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        return self.get_response(request)

    def process_view(self, request, view_func, view_args, view_kwargs):
        if request.method not in {"GET", "HEAD"} or request.path_info not in self.CATALOG_PATHS:
            return None

        connection = connections['default']
        original = connection.settings_dict
        try:
            # Only replace the thread-local wrapper's reference, never global OPTIONS.
            if original['ENGINE'] == 'django.db.backends.postgresql':
                options = {**original['OPTIONS'], 'connect_timeout': 2}
                connection.settings_dict = {**original, 'OPTIONS': options}
            connection.ensure_connection()
        except OperationalError:
            # Session initialization can fail after Django assigned a connection.
            if connection.connection is not None:
                connection.close()
            return JsonResponse(
                {"detail": "Catalog database temporarily unavailable."},
                status=503,
                headers={"Retry-After": str(self.RETRY_DELAY), "Cache-Control": "no-store"},
            )
        finally:
            connection.settings_dict = original
        return None
