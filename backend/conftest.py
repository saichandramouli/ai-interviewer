import asyncio

import pytest
from asgiref.sync import sync_to_async
from django.conf import settings
from django.db import connections


@pytest.fixture(scope="session")
def django_db_modify_db_settings():
    """Disable persistent DB connections (CONN_MAX_AGE=0) during the test session only."""
    for db_cfg in settings.DATABASES.values():
        db_cfg["CONN_MAX_AGE"] = 0
    for alias in connections:
        connections[alias].settings_dict["CONN_MAX_AGE"] = 0


@pytest.fixture(scope="session", autouse=True)
def _close_test_db_connections(django_db_setup):
    """
    Close connections owned by asgiref's thread-sensitive executor (used by
    pytest-asyncio + sync_to_async / Django async ORM) and the main thread
    before pytest-django drops the test database.
    """
    yield

    try:
        asyncio.run(sync_to_async(connections.close_all, thread_sensitive=True)())
    except Exception:
        pass
    connections.close_all()
