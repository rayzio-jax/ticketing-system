# tests/conftest.py
from collections.abc import AsyncGenerator, Callable
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import NullPool, make_url
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    create_async_engine,
)

from app.api.deps import get_db
from app.core.config import settings
from app.core.security import create_access_token, get_password_hash
from app.main import app
from app.models import Base, Event, TicketTier, User
from app.models.event import EventStatus
from app.models.user import UserRole


@pytest_asyncio.fixture(scope="session")
async def engine() -> AsyncGenerator[AsyncEngine]:
    url = make_url(settings.test_database_url)
    if not (url.database or "").endswith("_test"):
        pytest.exit("Refusing to run tests on a non-test database", returncode=1)

    engine = create_async_engine(url, poolclass=NullPool)

    # reset database if any table exists
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)

    # Begin to create a table
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    yield engine

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)

    await engine.dispose()


@pytest_asyncio.fixture
async def db_session(engine: AsyncEngine) -> AsyncGenerator[AsyncSession]:
    async with engine.connect() as conn:
        transaction = await conn.begin()
        session = AsyncSession(
            bind=conn,
            expire_on_commit=False,
            join_transaction_mode="create_savepoint",
        )
        try:
            yield session
        finally:
            await session.close()
            await transaction.rollback()


@pytest_asyncio.fixture
async def client(db_session: AsyncSession) -> AsyncGenerator[AsyncClient]:
    async def override_get_db():
        yield db_session

    previous_overrides = app.dependency_overrides.copy()
    app.dependency_overrides[get_db] = override_get_db

    try:
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
        ) as test_client:
            yield test_client
    finally:
        app.dependency_overrides = previous_overrides


@pytest_asyncio.fixture
async def customer(db_session: AsyncSession) -> AsyncGenerator[User]:
    user = User(
        email="customer@example.com",
        password_hash=get_password_hash("test-password-123"),
        role=UserRole.CUSTOMER,
    )
    db_session.add(user)
    await db_session.flush()
    yield user


@pytest_asyncio.fixture
async def admin(db_session: AsyncSession) -> AsyncGenerator[User]:
    user = User(
        email="admin@example.com",
        password_hash=get_password_hash("test-password-123"),
        role=UserRole.ADMIN,
    )
    db_session.add(user)
    await db_session.flush()
    yield user


@pytest_asyncio.fixture
async def published_event(db_session: AsyncSession) -> AsyncGenerator[Event]:
    event = Event(
        name="Test Event",
        venue="Test Venue",
        status=EventStatus.PUBLISHED,
        start_at=datetime.now(UTC) + timedelta(days=30),
    )
    db_session.add(event)
    await db_session.flush()
    yield event


@pytest_asyncio.fixture
async def draft_event(db_session: AsyncSession) -> AsyncGenerator[Event]:
    event = Event(
        name="Draft Event",
        venue="Test Venue",
        status=EventStatus.DRAFT,
        start_at=datetime.now(UTC) + timedelta(days=30),
    )
    db_session.add(event)
    await db_session.flush()
    yield event


@pytest_asyncio.fixture
async def ticket_tier(
    db_session: AsyncSession, published_event: Event
) -> AsyncGenerator[TicketTier]:
    tier = TicketTier(
        event_id=published_event.id,
        name="Standard",
        price=100_000,
        quota=10,
        sold=0,
    )
    db_session.add(tier)
    await db_session.flush()
    yield tier


@pytest.fixture
def auth_headers() -> Callable[[UUID], dict[str, str]]:
    def make_headers(user_id: UUID) -> dict[str, str]:
        return {"Authorization": f"Bearer {create_access_token(user_id)}"}

    return make_headers
