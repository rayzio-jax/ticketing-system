# tests/conftest.py
import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from alembic.config import Config
from httpx import ASGITransport, AsyncClient
from sqlalchemy import NullPool, make_url, text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from alembic import command
from app.api.deps import get_db
from app.core.config import settings
from app.core.security import create_access_token, get_password_hash
from app.main import app
from app.models import Base, Booking, Event, TicketTier, User
from app.models.booking import BookingStatus
from app.models.event import EventStatus
from app.models.user import UserRole

TEST_PASSWORD = "test-password-123"
HASHED_PASSWORD = get_password_hash(TEST_PASSWORD)


def _upgrade_test_database() -> None:
    config = Config(str(Path(__file__).resolve().parents[2] / "alembic.ini"))
    config.attributes["database_url"] = settings.test_database_url
    command.upgrade(config, "head")


@pytest_asyncio.fixture(scope="session")
async def engine() -> AsyncGenerator[AsyncEngine]:
    url = make_url(settings.test_database_url)
    if not (url.database or "").endswith("_test"):
        pytest.exit("Refusing to run tests on a non-test database", returncode=1)

    engine = create_async_engine(url, poolclass=NullPool)

    try:
        # Reset only the guarded test database before applying migrations.
        async with engine.begin() as conn:
            await conn.execute(text("DROP SCHEMA IF EXISTS public CASCADE"))
            await conn.execute(text("CREATE SCHEMA public"))
        await asyncio.to_thread(_upgrade_test_database)

        yield engine
    finally:
        async with engine.begin() as conn:
            await conn.execute(text("DROP SCHEMA IF EXISTS public CASCADE"))
            await conn.execute(text("CREATE SCHEMA public"))
        await engine.dispose()


@pytest_asyncio.fixture
async def db_session(engine: AsyncEngine) -> AsyncGenerator[AsyncSession]:
    async with engine.connect() as conn:
        transaction = await conn.begin()
        # "create_savepoint": session.commit() inside the app only releases a
        # savepoint, and the outer transaction is rolled back at the end.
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
    # Every request in the test uses the same session as the fixtures.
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


def _user_data(**overrides: Any) -> dict[str, Any]:
    return {
        "email": f"user-{uuid4().hex[:8]}@example.com",
        "password_hash": HASHED_PASSWORD,
        "role": UserRole.CUSTOMER,
    } | overrides


def _event_data(**overrides: Any) -> dict[str, Any]:
    return {
        "name": f"Event {uuid4().hex[:8]}",
        "venue": "Test Venue",
        "status": EventStatus.PUBLISHED,
        "start_at": datetime.now(UTC) + timedelta(days=30),
    } | overrides


def _tier_data(event: Event, **overrides: Any) -> dict[str, Any]:
    return {
        "event_id": event.id,
        "name": f"Tier {uuid4().hex[:6]}",
        "price": 100_000,
        "quota": 20,
        "sold": 0,
    } | overrides


def _booking_data(user: User, tier: TicketTier, **overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "user_id": user.id,
        "tier_id": tier.id,
        "qty": 1,
        "status": BookingStatus.PENDING,
        "expires_at": datetime.now(UTC) + timedelta(days=15),
        "idem_key": f"key-{uuid4().hex}",
    } | overrides
    data.setdefault("total_amount", data["qty"] * tier.price)
    return data


async def _insert[T](session: AsyncSession, obj: T) -> T:
    session.add(obj)
    await session.commit()
    await session.refresh(obj)
    return obj


# Factories
@pytest.fixture
def make_user(db_session: AsyncSession) -> Callable[..., Awaitable[User]]:
    async def _make(**overrides: Any) -> User:
        return await _insert(db_session, User(**_user_data(**overrides)))

    return _make


@pytest.fixture
def make_event(db_session: AsyncSession) -> Callable[..., Awaitable[Event]]:
    async def _make(**overrides: Any) -> Event:
        return await _insert(db_session, Event(**_event_data(**overrides)))

    return _make


@pytest.fixture
def make_tier(db_session: AsyncSession) -> Callable[..., Awaitable[TicketTier]]:
    async def _make(event: Event, **overrides: Any) -> TicketTier:
        return await _insert(db_session, TicketTier(**_tier_data(event, **overrides)))

    return _make


@pytest.fixture
def make_booking(db_session: AsyncSession) -> Callable[..., Awaitable[Booking]]:
    # Creates a booking directly in the database (no API call). Use
    # expires_at=<a past datetime> to test expiry.
    async def _make(user: User, tier: TicketTier, **overrides: Any) -> Booking:
        data = _booking_data(user, tier, **overrides)
        if data["status"] in (BookingStatus.PENDING, BookingStatus.PAID):
            # Keep the stock counter consistent with the booking.
            tier.sold += data["qty"]
        return await _insert(db_session, Booking(**data))

    return _make


# Ready-data
@pytest_asyncio.fixture
async def customer(make_user: Callable[..., Awaitable[User]]) -> User:
    return await make_user(email="customer@example.com")


@pytest_asyncio.fixture
async def other_customer(make_user: Callable[..., Awaitable[User]]) -> User:
    return await make_user(email="other-customer@example.com")


@pytest_asyncio.fixture
async def admin(make_user: Callable[..., Awaitable[User]]) -> User:
    return await make_user(email="admin@example.com", role=UserRole.ADMIN)


@pytest_asyncio.fixture
async def published_event(make_event: Callable[..., Awaitable[Event]]) -> Event:
    return await make_event(status=EventStatus.PUBLISHED)


@pytest_asyncio.fixture
async def draft_event(make_event: Callable[..., Awaitable[Event]]) -> Event:
    return await make_event(status=EventStatus.DRAFT)


@pytest_asyncio.fixture
async def ticket_tier(
    make_tier: Callable[..., Awaitable[TicketTier]], published_event: Event
) -> TicketTier:
    return await make_tier(published_event, name="Standard")


@pytest_asyncio.fixture
async def booking(
    make_booking: Callable[..., Awaitable[Booking]], user: User, tier: TicketTier
) -> Booking:
    return await make_booking(customer, ticket_tier)


# Auth helpers
@pytest.fixture
def auth_headers() -> Callable[[UUID], dict[str, str]]:
    def make_headers(user_id: UUID) -> dict[str, str]:
        return {"Authorization": f"Bearer {create_access_token(user_id)}"}

    return make_headers


@pytest.fixture
def customer_headers(
    customer: User, auth_headers: Callable[[UUID], dict[str, str]]
) -> dict[str, str]:
    return auth_headers(customer.id)


@pytest.fixture
def admin_headers(
    admin: User, auth_headers: Callable[[UUID], dict[str, str]]
) -> dict[str, str]:
    return auth_headers(admin.id)


# Concurrency tests
async def _truncate_all(engine: AsyncEngine) -> None:
    tables = ", ".join(f'"{table.name}"' for table in Base.metadata.sorted_tables)
    async with engine.begin() as conn:
        await conn.execute(text(f"TRUNCATE {tables} RESTART IDENTITY CASCADE"))


@pytest_asyncio.fixture
async def committed_session_factory(
    engine: AsyncEngine,
) -> AsyncGenerator[async_sessionmaker[AsyncSession]]:
    # Open one session per simulated user: async with committed_session_factory() as db
    # Anything committed through it is removed again after the test.
    await _truncate_all(engine)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await _truncate_all(engine)


@pytest_asyncio.fixture
async def committed_client(
    committed_session_factory: async_sessionmaker[AsyncSession],
) -> AsyncGenerator[AsyncClient]:
    # Like `client`, but every request gets its own session and connection, so
    # requests sent with asyncio.gather really run in parallel.
    async def override_get_db() -> AsyncGenerator[AsyncSession]:
        async with committed_session_factory() as session:
            yield session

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


@pytest.fixture
def make_committed_user(
    committed_session_factory: async_sessionmaker[AsyncSession],
) -> Callable[..., Awaitable[User]]:
    async def _make(**overrides: Any) -> User:
        async with committed_session_factory() as db:
            return await _insert(db, User(**_user_data(**overrides)))

    return _make


@pytest.fixture
def make_committed_event(
    committed_session_factory: async_sessionmaker[AsyncSession],
) -> Callable[..., Awaitable[Event]]:
    async def _make(**overrides: Any) -> Event:
        async with committed_session_factory() as db:
            return await _insert(db, Event(**_event_data(**overrides)))

    return _make


@pytest.fixture
def make_committed_tier(
    committed_session_factory: async_sessionmaker[AsyncSession],
) -> Callable[..., Awaitable[TicketTier]]:
    async def _make(event: Event, **overrides: Any) -> TicketTier:
        async with committed_session_factory() as db:
            return await _insert(db, TicketTier(**_tier_data(event, **overrides)))

    return _make
