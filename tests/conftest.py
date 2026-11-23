import pytest


@pytest.fixture(autouse=True)
def _fresh_dashboard_cache():
    # The dashboard caches heavy counts for 30-300 seconds; tests need fresh numbers.
    try:
        from app import web
        web._CACHE.clear()
    except Exception:
        pass
    yield
