from pathlib import Path

import pytest_asyncio

from app.db.session import (
    configure_database,
    create_engine_from_settings,
    dispose_db,
    init_db,
)
from app.settings import Settings


@pytest_asyncio.fixture
async def db_session_factory(tmp_path: Path):
    """Isolated file-backed SQLite (WAL) database per test for real concurrency checks."""
    db_path = tmp_path / "test_dellivery.db"
    settings = Settings(
        database_url=f"sqlite+aiosqlite:///{db_path.as_posix()}",
        enable_background_workers=False,
    )
    engine = create_engine_from_settings(settings)
    factory = configure_database(engine)
    await init_db(engine)
    try:
        yield factory
    finally:
        await dispose_db()
