import asyncio
from collections import Counter
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models import Booking, Event, TicketTier, User
from app.models.booking import BookingStatus
from app.models.user import UserRole
from app.tasks.expiry import expire_bookings

QUOTA = 10
# Send more requests than available tickets to force quota conflicts.
USERS = 30
RETRIES = 10

MakeUser = Callable[..., Awaitable[User]]
MakeEvent = Callable[..., Awaitable[Event]]
MakeTier = Callable[..., Awaitable[TicketTier]]


async def _stock_report(
    session_factory: async_sessionmaker[AsyncSession], tier_id: int
) -> tuple[int, int]:
    """Return (tickets really booked, tier.sold) straight from the database."""
    # A separate session reads committed results after all requests finish.
    async with session_factory() as db:
        booked = await db.scalar(
            # Sum quantities from bookings independently of the tier's sold counter.
            select(func.coalesce(func.sum(Booking.qty), 0)).where(
                Booking.tier_id == tier_id
            )
        )
        sold = await db.scalar(select(TicketTier.sold).where(TicketTier.id == tier_id))
    return int(booked or 0), int(sold or 0)


@pytest.mark.asyncio
async def test_concurrent_booking_requests_never_exceed_quota(
    committed_client: AsyncClient,
    committed_session_factory: async_sessionmaker[AsyncSession],
    make_committed_user: MakeUser,
    make_committed_event: MakeEvent,
    make_committed_tier: MakeTier,
    auth_headers: Callable[[UUID], dict[str, str]],
) -> None:
    """HTTP level: the same scenario through POST /bookings."""
    event = await make_committed_event()
    tier = await make_committed_tier(event, quota=QUOTA)
    users = [await make_committed_user() for _ in range(USERS)]

    # Expand one POST coroutine per user; gather runs them concurrently.
    results = await asyncio.gather(
        *(
            committed_client.post(
                "/api/v1/bookings",
                json={"tier_id": tier.id, "qty": 1},
                headers={
                    **auth_headers(user.id),
                    "Idempotency-Key": f"booking-key-{index}",
                },
            )
            for index, user in enumerate(users)
        ),
        return_exceptions=True,
    )
    # Keep HTTP status codes and unexpected raised exceptions distinguishable.
    codes = Counter(
        result.status_code if isinstance(result, Response) else "error"
        for result in results
    )

    booked, sold = await _stock_report(committed_session_factory, tier.id)

    # First ensure neither persisted booking quantities nor the stock counter oversold.
    assert booked <= QUOTA, (
        f"OVERSOLD: {booked} tickets booked for a quota of {QUOTA} "
        f"(tier.sold says {sold}, responses: {dict(codes)})"
    )
    # Every request should either book successfully or be rejected for the quota.
    assert set(codes) <= {201, 409}, codes
    # With 30 users competing for 10 tickets, exactly 10 bookings must succeed.
    assert codes[201] == booked == sold == QUOTA, codes


@pytest.mark.asyncio
async def test_concurrent_retries_with_same_key_create_one_booking(
    committed_client: AsyncClient,
    committed_session_factory: async_sessionmaker[AsyncSession],
    make_committed_user: MakeUser,
    make_committed_event: MakeEvent,
    make_committed_tier: MakeTier,
    auth_headers: Callable[[UUID], dict[str, str]],
) -> None:
    event = await make_committed_event()
    tier = await make_committed_tier(event, quota=QUOTA)
    user = await make_committed_user()
    headers = {
        **auth_headers(user.id),
        "Idempotency-Key": "concurrent-same-key",
    }

    results = await asyncio.gather(
        *(
            committed_client.post(
                "/api/v1/bookings",
                json={"tier_id": tier.id, "qty": 1},
                headers=headers,
            )
            for _ in range(RETRIES)
        ),
        return_exceptions=True,
    )
    errors = [result for result in results if isinstance(result, Exception)]
    assert not errors, [repr(error) for error in errors]
    codes = Counter(
        result.status_code if isinstance(result, Response) else "error"
        for result in results
    )
    booking_ids = {
        result.json()["id"]
        for result in results
        if isinstance(result, Response) and result.status_code == 201
    }
    booked, sold = await _stock_report(committed_session_factory, tier.id)

    assert codes == Counter({201: RETRIES}), codes
    assert len(booking_ids) == 1
    assert booked == sold == 1


@pytest.mark.asyncio
async def test_concurrent_same_key_on_different_tiers_returns_conflict(
    committed_client: AsyncClient,
    committed_session_factory: async_sessionmaker[AsyncSession],
    make_committed_user: MakeUser,
    make_committed_event: MakeEvent,
    make_committed_tier: MakeTier,
    auth_headers: Callable[[UUID], dict[str, str]],
) -> None:
    event = await make_committed_event()
    tier_a = await make_committed_tier(event, name="Tier A", quota=QUOTA)
    tier_b = await make_committed_tier(event, name="Tier B", quota=QUOTA)
    user = await make_committed_user()
    headers = {
        **auth_headers(user.id),
        "Idempotency-Key": "concurrent-key-different-tiers",
    }

    async with committed_session_factory() as lock_session:
        await lock_session.scalar(
            select(Event).where(Event.id == event.id).with_for_update()
        )
        task_a = asyncio.create_task(
            committed_client.post(
                "/api/v1/bookings",
                json={"tier_id": tier_a.id, "qty": 1},
                headers=headers,
            )
        )
        task_b = asyncio.create_task(
            committed_client.post(
                "/api/v1/bookings",
                json={"tier_id": tier_b.id, "qty": 1},
                headers=headers,
            )
        )
        await _wait_for_event_lock_waiters(committed_session_factory, 2)
        await lock_session.commit()

    results = await asyncio.gather(task_a, task_b, return_exceptions=True)
    errors = [result for result in results if isinstance(result, Exception)]
    assert not errors, [repr(error) for error in errors]

    codes = Counter(
        result.status_code for result in results if isinstance(result, Response)
    )
    stock_a = await _stock_report(committed_session_factory, tier_a.id)
    stock_b = await _stock_report(committed_session_factory, tier_b.id)

    assert codes == Counter({201: 1, 409: 1}), codes
    assert sum(booked for booked, _ in (stock_a, stock_b)) == 1
    assert sum(sold for _, sold in (stock_a, stock_b)) == 1


@pytest.mark.asyncio
async def test_concurrent_different_keys_create_only_one_pending_booking(
    committed_client: AsyncClient,
    committed_session_factory: async_sessionmaker[AsyncSession],
    make_committed_user: MakeUser,
    make_committed_event: MakeEvent,
    make_committed_tier: MakeTier,
    auth_headers: Callable[[UUID], dict[str, str]],
) -> None:
    event = await make_committed_event()
    tier = await make_committed_tier(event, quota=QUOTA)
    user = await make_committed_user()
    user_headers = auth_headers(user.id)

    results = await asyncio.gather(
        *(
            committed_client.post(
                "/api/v1/bookings",
                json={"tier_id": tier.id, "qty": 1},
                headers={
                    **user_headers,
                    "Idempotency-Key": f"concurrent-different-key-{index}",
                },
            )
            for index in range(RETRIES)
        ),
        return_exceptions=True,
    )
    errors = [result for result in results if isinstance(result, Exception)]
    assert not errors, [repr(error) for error in errors]
    codes = Counter(
        result.status_code if isinstance(result, Response) else "error"
        for result in results
    )
    booked, sold = await _stock_report(committed_session_factory, tier.id)

    assert codes == Counter({201: 1, 409: RETRIES - 1}), codes
    assert booked == sold == 1


@pytest.mark.asyncio
async def test_concurrent_bookings_across_tiers_respect_user_event_limit(
    committed_client: AsyncClient,
    committed_session_factory: async_sessionmaker[AsyncSession],
    make_committed_user: MakeUser,
    make_committed_event: MakeEvent,
    make_committed_tier: MakeTier,
    auth_headers: Callable[[UUID], dict[str, str]],
) -> None:
    event = await make_committed_event()
    tiers = [
        await make_committed_tier(event, name=f"Tier {index}", quota=10)
        for index in range(10)
    ]
    user = await make_committed_user()
    headers = auth_headers(user.id)

    results = await asyncio.gather(
        *(
            committed_client.post(
                "/api/v1/bookings",
                json={"tier_id": tier.id, "qty": 2},
                headers={
                    **headers,
                    "Idempotency-Key": f"concurrent-user-limit-{index}",
                },
            )
            for index, tier in enumerate(tiers)
        ),
        return_exceptions=True,
    )
    errors = [result for result in results if isinstance(result, Exception)]
    assert not errors, [repr(error) for error in errors]

    codes = Counter(
        result.status_code for result in results if isinstance(result, Response)
    )
    async with committed_session_factory() as db:
        booked = await db.scalar(
            select(func.coalesce(func.sum(Booking.qty), 0))
            .select_from(Booking)
            .join(TicketTier, TicketTier.id == Booking.tier_id)
            .where(
                Booking.user_id == user.id,
                TicketTier.event_id == event.id,
                Booking.status.in_((BookingStatus.PENDING, BookingStatus.PAID)),
            )
        )
        sold = await db.scalar(
            select(func.coalesce(func.sum(TicketTier.sold), 0)).where(
                TicketTier.event_id == event.id
            )
        )

    assert codes == Counter({201: 5, 409: 5}), codes
    assert booked == sold == 10


async def _active_stock_report(
    session_factory: async_sessionmaker[AsyncSession], tier_id: int
) -> tuple[int, int]:
    """Return (active reserved qty, tier.sold) straight from the database."""
    async with session_factory() as db:
        reserved = await db.scalar(
            select(func.coalesce(func.sum(Booking.qty), 0)).where(
                Booking.tier_id == tier_id,
                Booking.status.in_((BookingStatus.PENDING, BookingStatus.PAID)),
            )
        )
        sold = await db.scalar(select(TicketTier.sold).where(TicketTier.id == tier_id))
    return int(reserved or 0), int(sold or 0)


async def _wait_for_event_lock_waiters(
    session_factory: async_sessionmaker[AsyncSession], expected: int
) -> None:
    """Wait until the expected number of API requests are blocked on an Event row."""
    deadline = asyncio.get_running_loop().time() + 5
    query = text(
        """
        SELECT count(*)
        FROM pg_stat_activity
        WHERE pid <> pg_backend_pid()
          AND datname = current_database()
          AND state = 'active'
          AND wait_event_type = 'Lock'
          AND query ILIKE '%FROM events%'
        """
    )
    while asyncio.get_running_loop().time() < deadline:
        async with session_factory() as db:
            waiting = await db.scalar(query)
        if waiting >= expected:
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"Expected {expected} API requests waiting on Event locks")


@pytest.mark.asyncio
async def test_concurrent_cancellations_release_stock_once(
    committed_client: AsyncClient,
    committed_session_factory: async_sessionmaker[AsyncSession],
    make_committed_user: MakeUser,
    make_committed_event: MakeEvent,
    make_committed_tier: MakeTier,
    auth_headers: Callable[[UUID], dict[str, str]],
) -> None:
    event = await make_committed_event()
    tier = await make_committed_tier(event, quota=QUOTA)
    user = await make_committed_user()
    headers = auth_headers(user.id)

    created = await committed_client.post(
        "/api/v1/bookings",
        json={"tier_id": tier.id, "qty": 3},
        headers={**headers, "Idempotency-Key": "cancel-race-booking"},
    )
    assert created.status_code == 201
    booking_id = created.json()["id"]

    results = await asyncio.gather(
        *(
            committed_client.patch(
                f"/api/v1/bookings/{booking_id}/cancel",
                headers=headers,
            )
            for _ in range(RETRIES)
        ),
        return_exceptions=True,
    )
    errors = [result for result in results if isinstance(result, Exception)]
    assert not errors, [repr(error) for error in errors]
    codes = Counter(
        result.status_code if isinstance(result, Response) else "error"
        for result in results
    )
    reserved, sold = await _active_stock_report(committed_session_factory, tier.id)

    assert codes == Counter({200: 1, 409: RETRIES - 1}), codes
    assert reserved == sold == 0


@pytest.mark.asyncio
async def test_booking_waits_for_event_status_update(
    committed_client: AsyncClient,
    committed_session_factory: async_sessionmaker[AsyncSession],
    make_committed_user: MakeUser,
    make_committed_event: MakeEvent,
    make_committed_tier: MakeTier,
    auth_headers: Callable[[UUID], dict[str, str]],
) -> None:
    event = await make_committed_event()
    tier = await make_committed_tier(event, quota=QUOTA)
    admin = await make_committed_user(role=UserRole.ADMIN)
    customer = await make_committed_user()

    async with committed_session_factory() as lock_session:
        await lock_session.scalar(
            select(Event).where(Event.id == event.id).with_for_update()
        )

        update_task = asyncio.create_task(
            committed_client.patch(
                f"/api/v1/events/{event.id}",
                json={"status": "ended"},
                headers=auth_headers(admin.id),
            )
        )
        await _wait_for_event_lock_waiters(committed_session_factory, 1)

        booking_task = asyncio.create_task(
            committed_client.post(
                "/api/v1/bookings",
                json={"tier_id": tier.id, "qty": 1},
                headers={
                    **auth_headers(customer.id),
                    "Idempotency-Key": "booking-raced-with-event-end",
                },
            )
        )
        await _wait_for_event_lock_waiters(committed_session_factory, 2)
        await lock_session.commit()

    update_response, booking_response = await asyncio.gather(
        update_task, booking_task
    )
    booked, sold = await _stock_report(committed_session_factory, tier.id)

    assert update_response.status_code == 200
    assert update_response.json()["status"] == "ended"
    assert booking_response.status_code == 404
    assert booked == sold == 0


@pytest.mark.asyncio
async def test_concurrent_booking_cancel_and_expiry_avoid_deadlocks(
    committed_client: AsyncClient,
    committed_session_factory: async_sessionmaker[AsyncSession],
    make_committed_user: MakeUser,
    make_committed_event: MakeEvent,
    make_committed_tier: MakeTier,
    auth_headers: Callable[[UUID], dict[str, str]],
) -> None:
    event = await make_committed_event()
    tier_a = await make_committed_tier(event, name="Tier A", quota=10)
    tier_b = await make_committed_tier(event, name="Tier B", quota=10)

    # Seed active and overdue pending bookings across two tiers to force
    # overlapping lock paths between expiry, cancellation, and new bookings.
    cancellable_bookings: list[tuple[UUID, UUID]] = []
    stale_users: list[tuple[User, TicketTier]] = []
    async with committed_session_factory() as db:
        now = datetime.now(UTC)
        for index, tier in enumerate((tier_a, tier_b)):
            for j in range(3):
                user = await make_committed_user()
                booking = Booking(
                    user_id=user.id,
                    tier_id=tier.id,
                    qty=1,
                    total_amount=tier.price,
                    status=BookingStatus.PENDING,
                    expires_at=now + timedelta(minutes=10),
                    idem_key=f"active-cancel-{index}-{j}-{uuid4().hex}",
                )
                db.add(booking)
                await db.flush()
                cancellable_bookings.append((user.id, booking.id))

                stale_user = await make_committed_user()
                db.add(
                    Booking(
                        user_id=stale_user.id,
                        tier_id=tier.id,
                        qty=1,
                        total_amount=tier.price,
                        status=BookingStatus.PENDING,
                        expires_at=now - timedelta(minutes=5),
                        idem_key=f"stale-{index}-{j}-{uuid4().hex}",
                    )
                )
                stale_users.append((stale_user, tier))

            tier_row = await db.get(TicketTier, tier.id)
            assert tier_row is not None
            tier_row.sold = 6
        await db.commit()

    fresh_users = [await make_committed_user() for _ in range(10)]

    async def _run_expiry() -> int:
        async with committed_session_factory() as db:
            return await expire_bookings(db)

    tasks = [
        *(
            committed_client.patch(
                f"/api/v1/bookings/{booking_id}/cancel",
                headers=auth_headers(user_id),
            )
            for user_id, booking_id in cancellable_bookings
        ),
        *(
            committed_client.post(
                "/api/v1/bookings",
                json={"tier_id": tier.id, "qty": 1},
                headers={
                    **auth_headers(user.id),
                    "Idempotency-Key": f"rebook-{uuid4().hex}",
                },
            )
            for user, tier in stale_users
        ),
        *(
            committed_client.post(
                "/api/v1/bookings",
                json={
                    "tier_id": tier_a.id if index % 2 == 0 else tier_b.id,
                    "qty": 1,
                },
                headers={
                    **auth_headers(user.id),
                    "Idempotency-Key": f"fresh-{index}-{uuid4().hex}",
                },
            )
            for index, user in enumerate(fresh_users)
        ),
        _run_expiry(),
        _run_expiry(),
    ]

    results = await asyncio.gather(*tasks, return_exceptions=True)
    errors = [result for result in results if isinstance(result, Exception)]
    assert not errors, [repr(error) for error in errors]

    http_codes = {
        result.status_code for result in results if isinstance(result, Response)
    }
    assert http_codes <= {200, 201, 409}, http_codes

    for tier in (tier_a, tier_b):
        reserved, sold = await _active_stock_report(committed_session_factory, tier.id)
        assert 0 <= sold <= tier.quota
        assert reserved == sold
