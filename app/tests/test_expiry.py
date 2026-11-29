from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Booking, Event, TicketTier, User
from app.models.booking import BookingStatus
from app.tasks.expiry import expire_bookings


@pytest.mark.asyncio
async def test_expire_bookings_releases_reserved_tickets(
    db_session: AsyncSession,
    customer: User,
    published_event: Event,
    ticket_tier: TicketTier,
) -> None:
    second_tier = TicketTier(
        event_id=published_event.id,
        name="Balcony",
        price=120_000,
        quota=10,
        sold=1,
    )
    ticket_tier.sold = 5
    db_session.add(second_tier)
    other_users = [
        User(email=f"expiry-user-{index}@example.com", password_hash="unused")
        for index in range(3)
    ]
    db_session.add_all(other_users)
    await db_session.flush()
    bookings = [
        Booking(
            user_id=customer.id,
            tier_id=ticket_tier.id,
            qty=2,
            total_amount=200_000,
            status=BookingStatus.PENDING,
            expires_at=datetime.now(UTC) - timedelta(minutes=5),
            idem_key="expired-booking-1",
        ),
        Booking(
            user_id=other_users[0].id,
            tier_id=ticket_tier.id,
            qty=3,
            total_amount=300_000,
            status=BookingStatus.PENDING,
            expires_at=datetime.now(UTC) - timedelta(minutes=1),
            idem_key="expired-booking-2",
        ),
        Booking(
            user_id=other_users[1].id,
            tier_id=second_tier.id,
            qty=1,
            total_amount=120_000,
            status=BookingStatus.PENDING,
            expires_at=datetime.now(UTC) - timedelta(seconds=1),
            idem_key="expired-booking-3",
        ),
        Booking(
            user_id=other_users[2].id,
            tier_id=ticket_tier.id,
            qty=1,
            total_amount=100_000,
            status=BookingStatus.PENDING,
            expires_at=datetime.now(UTC) + timedelta(minutes=10),
            idem_key="active-booking",
        ),
    ]
    db_session.add_all(bookings)
    await db_session.flush()

    expired_count = await expire_bookings(db_session)

    assert expired_count == 3
    await db_session.refresh(ticket_tier)
    await db_session.refresh(second_tier)
    assert ticket_tier.sold == 0
    assert second_tier.sold == 0

    statuses = (
        await db_session.scalars(
            select(Booking.status).where(
                Booking.id.in_([booking.id for booking in bookings])
            )
        )
    ).all()
    assert statuses.count(BookingStatus.EXPIRED) == 3
    assert statuses.count(BookingStatus.PENDING) == 1


@pytest.mark.asyncio
async def test_expire_bookings_returns_zero_when_none_are_due(
    db_session: AsyncSession,
    customer: User,
    ticket_tier: TicketTier,
) -> None:
    booking = Booking(
        user_id=customer.id,
        tier_id=ticket_tier.id,
        qty=1,
        total_amount=ticket_tier.price,
        status=BookingStatus.PENDING,
        expires_at=datetime.now(UTC) + timedelta(minutes=10),
        idem_key="still-active-booking",
    )
    ticket_tier.sold = 1
    db_session.add(booking)
    await db_session.flush()

    expired_count = await expire_bookings(db_session)

    assert expired_count == 0
    await db_session.refresh(booking)
    await db_session.refresh(ticket_tier)
    assert booking.status == BookingStatus.PENDING
    assert ticket_tier.sold == 1
