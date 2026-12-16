from pathlib import Path

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


def _migration_head() -> str:
    config = Config(str(Path(__file__).resolve().parents[2] / "alembic.ini"))
    head = ScriptDirectory.from_config(config).get_current_head()
    assert head is not None
    return head


@pytest.mark.asyncio
async def test_database_is_upgraded_to_latest_migration(
    db_session: AsyncSession,
) -> None:
    revision = await db_session.scalar(text("SELECT version_num FROM alembic_version"))

    assert revision == _migration_head()


@pytest.mark.asyncio
async def test_pending_booking_unique_index_is_created_by_migration(
    db_session: AsyncSession,
) -> None:
    index = (
        await db_session.execute(
            text(
                """
                SELECT idx.indisunique AS is_unique,
                       pg_get_indexdef(idx.indexrelid) AS definition,
                       pg_get_expr(idx.indpred, idx.indrelid) AS predicate
                FROM pg_index AS idx
                JOIN pg_class AS index_table ON index_table.oid = idx.indexrelid
                JOIN pg_class AS table_name ON table_name.oid = idx.indrelid
                JOIN pg_namespace AS schema_name
                  ON schema_name.oid = table_name.relnamespace
                WHERE index_table.relname = :index_name
                  AND table_name.relname = 'bookings'
                  AND schema_name.nspname = current_schema()
                """
            ),
            {"index_name": "uq_bookings_pending_user_tier"},
        )
    ).mappings().one_or_none()

    assert index is not None
    assert index["is_unique"] is True
    assert "(user_id, tier_id)" in index["definition"]
    assert index["predicate"] is not None
    assert "status" in index["predicate"]
    assert "pending" in index["predicate"]
