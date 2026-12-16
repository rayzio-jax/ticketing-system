import logging

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import SessionLocal
from app.models import Booking, Payment, TicketTier
from app.models.booking import BookingStatus
from app.models.payment import PaymentStatus

logger = logging.getLogger(__name__)


async def expire_bookings(db: AsyncSession) -> int:
    # Identify affected tiers without locking first, then lock TicketTier rows
    # in ascending id order before updating Booking rows to avoid deadlocks.
    due_tier_ids = (
        await db.scalars(
            select(Booking.tier_id)
            .where(
                Booking.status == BookingStatus.PENDING,
                Booking.expires_at <= func.now(),
            )
            .distinct()
            .order_by(Booking.tier_id)
        )
    ).all()

    if not due_tier_ids:
        await db.commit()
        logger.info("No expired payment or booking has resolved")
        return 0

    await db.execute(
        select(TicketTier.id)
        .where(TicketTier.id.in_(due_tier_ids))
        .order_by(TicketTier.id)
        .with_for_update()
    )

    due_booking_ids = (
        await db.scalars(
            select(Booking.id).where(
                Booking.tier_id.in_(due_tier_ids),
                Booking.status == BookingStatus.PENDING,
                Booking.expires_at <= func.now(),
            )
        )
    ).all()

    await db.execute(
        update(Payment)
        .where(
            Payment.booking_id.in_(due_booking_ids),
            Payment.status == PaymentStatus.PENDING,
        )
        .values(status=PaymentStatus.FAILED)
    )

    expired = (
        await db.execute(
            update(Booking)
            .where(
                Booking.id.in_(due_booking_ids),
                Booking.status == BookingStatus.PENDING,
                Booking.expires_at <= func.now(),
            )
            .values(status=BookingStatus.EXPIRED)
            .returning(Booking.tier_id, Booking.qty)
        )
    ).all()

    released: dict[int, int] = {}
    for tier_id, qty in expired:
        released[tier_id] = released.get(tier_id, 0) + qty

    for tier_id in sorted(released):
        await db.execute(
            update(TicketTier)
            .where(TicketTier.id == tier_id)
            .values(sold=TicketTier.sold - released[tier_id])
        )
    await db.commit()
    if len(expired) > 0:
        logger.info("Booking resolved: %d`", len(expired))
    else:
        logger.info("No expired booking has resolved")
    return len(expired)


async def run_expiry() -> None:
    async with SessionLocal() as db:
        await expire_bookings(db)
