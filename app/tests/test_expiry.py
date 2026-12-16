from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Booking, Event, Payment, TicketTier, User
from app.models.booking import BookingStatus
from app.models.payment import PaymentStatus
from app.tasks.expiry import expire_bookings


@pytest.mark.asyncio
async def test_expire_bookings_releases_reserved_tickets(
    db_session: AsyncSession,
    customer: User,
    published_event: Event,
    ticket_tier: TicketTier,
    make_user: Callable[..., Awaitable[User]],
    make_tier: Callable[..., Awaitable[TicketTier]],
    make_booking: Callable[..., Awaitable[Booking]],
) -> None:
    second_tier = await make_tier(
        published_event,
        name="Balcony",
        price=120_000,
        quota=10,
    )
    other_users = [
        await make_user(email=f"expiry-user-{index}@example.com")
        for index in range(3)
    ]
    now = await db_session.scalar(select(func.now()))
    assert now is not None
    bookings = [
        await make_booking(
            customer,
            ticket_tier,
            qty=2,
            expires_at=now - timedelta(minutes=5),
            idem_key="expired-booking-1",
        ),
        await make_booking(
            other_users[0],
            ticket_tier,
            qty=3,
            expires_at=now - timedelta(minutes=1),
            idem_key="expired-booking-2",
        ),
        await make_booking(
            other_users[1],
            second_tier,
            expires_at=now - timedelta(seconds=1),
            idem_key="expired-booking-3",
        ),
        await make_booking(
            other_users[2],
            ticket_tier,
            expires_at=now + timedelta(minutes=10),
            idem_key="active-booking",
        ),
    ]
    pending_payment = Payment(
        booking_id=bookings[0].id,
        amount=bookings[0].total_amount,
        status=PaymentStatus.PENDING,
        idem_key="pending-expiry-payment",
    )
    successful_payment = Payment(
        booking_id=bookings[1].id,
        amount=bookings[1].total_amount,
        status=PaymentStatus.SUCCESS,
        idem_key="successful-expiry-payment",
    )
    db_session.add_all([pending_payment, successful_payment])
    await db_session.flush()

    expired_count = await expire_bookings(db_session)

    assert expired_count == 3
    assert pending_payment.status == PaymentStatus.FAILED
    assert successful_payment.status == PaymentStatus.SUCCESS
    await db_session.refresh(ticket_tier)
    await db_session.refresh(second_tier)
    assert ticket_tier.sold == 1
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
    make_booking: Callable[..., Awaitable[Booking]],
) -> None:
    booking = await make_booking(
        customer,
        ticket_tier,
        expires_at=datetime.now(UTC) + timedelta(minutes=10),
        idem_key="still-active-booking",
    )

    expired_count = await expire_bookings(db_session)

    assert expired_count == 0
    await db_session.refresh(booking)
    await db_session.refresh(ticket_tier)
    assert booking.status == BookingStatus.PENDING
    assert ticket_tier.sold == 1
