import asyncio
from collections import Counter
from collections.abc import Awaitable, Callable
from uuid import UUID

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models import Booking, Event, TicketTier, User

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
