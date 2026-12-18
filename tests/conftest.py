import pytest


@pytest.fixture
def signed_in_admin(monkeypatch):
    """Older route tests exercise the full console using real login and CSRF."""
    import app
    from access.probe import isolated_application

    with isolated_application(app.create_app, admin=True) as instance:
        monkeypatch.setattr(app, "app", instance)
        yield
