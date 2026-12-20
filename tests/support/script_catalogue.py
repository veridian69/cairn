"""Provision isolated PostgreSQL catalogues for the standalone script tests."""

from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from datetime import UTC, datetime
from uuid import uuid4

import pytest

from cairn.catalogue.pg_migration import initialise_instance
from cairn.runtime.config import CairnConfig, DeliveryConfig, HttpConfig, PathConfig
from support.postgres import server_for
from support.served import store_block


@pytest.fixture(scope="module")
def script_catalogue(
    pytestconfig: pytest.Config, tmp_path_factory: pytest.TempPathFactory
) -> Callable[[], AbstractContextManager[CairnConfig]]:
    @contextmanager
    def provision() -> Iterator[CairnConfig]:
        server = server_for(pytestconfig, "script_catalogue")
        name = server.create_database()
        try:
            database = server.database(name)
            root = tmp_path_factory.mktemp("script-catalogue")
            credentials = root / "credentials"
            instance = uuid4()
            initialise_instance(database.owner.login(), instance, datetime.now(UTC))
            yield CairnConfig(
                schema_version="cairn.config/v1",
                instance_id=instance,
                mode="test",
                http=HttpConfig(host="127.0.0.1", port=8000),
                paths=PathConfig(data=root / "data", credentials=credentials),
                store=store_block(database, credentials),
                delivery=DeliveryConfig(repair_cap=0),
            )
        finally:
            server.drop_database(name)

    return provision
