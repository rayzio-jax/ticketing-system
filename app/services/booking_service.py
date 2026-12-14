from datetime import timedelta
from uuid import UUID

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.exceptions import ConflictError, NotFoundError
from app.core.pagination import paginate
from app.models import Booking, Event, TicketTier, User
from app.models.booking import BookingStatus
from app.models.event import EventStatus
from app.schemas.booking import BookingListParams, BookingRequest


async def _tickets_held(db: AsyncSession, user_id: UUID, event_id: UUID) -> int:
    """Find the total tickets held by a user"""
    total = await db.scalar(
        select(func.coalesce(func.sum(Booking.qty), 0))
        .select_from(Booking)
        .join(TicketTier, TicketTier.id == Booking.tier_id)
        .where(
            Booking.user_id == user_id,
            TicketTier.event_id == event_id,
            Booking.status.in_((BookingStatus.PENDING, BookingStatus.PAID)),
        )
    )
    return int(total or 0)


async def _find_duplicate_booking(db: AsyncSession, user_id: UUID, idem_key: str):
    """Find the booking created for this user and idempotency key."""
    return await db.scalar(
        select(Booking).where(Booking.user_id == user_id, Booking.idem_key == idem_key)
    )


async def _find_pending_booking(
    db: AsyncSession, user_id: UUID, tier_id: int, *, active_only: bool = True
) -> Booking | None:
    """Find a pending booking for the same user and ticket tier."""
    stmt = select(Booking).where(
        Booking.user_id == user_id,
        Booking.tier_id == tier_id,
        Booking.status == BookingStatus.PENDING,
    )
    if active_only:
        stmt = stmt.where(Booking.expires_at > func.now())
    return await db.scalar(stmt)


async def _expire_stale_pending_booking(
    db: AsyncSession, user_id: UUID, tier_id: int
) -> int:
    """Expire overdue pending bookings and return the released ticket quantity."""
    expired = (
        (
            await db.execute(
                update(Booking)
                .where(
                    Booking.user_id == user_id,
                    Booking.tier_id == tier_id,
                    Booking.status == BookingStatus.PENDING,
                    Booking.expires_at <= func.now(),
                )
                .values(status=BookingStatus.EXPIRED)
                .returning(Booking.qty)
            )
        )
        .scalars()
        .all()
    )
    return sum(expired)


def _ensure_same_request(payload: BookingRequest, booking: Booking):
    """Reject an idempotency key reused with a different booking request."""
    if booking.tier_id != payload.tier_id or booking.qty != payload.qty:
        raise ConflictError("Idempotency key was already used with a different request")


async def create_booking(
    db: AsyncSession, user: User, idem_key: str, payload: BookingRequest
) -> Booking:
    """Create a ticket reservation or replay an existing idempotent request.

    The booking is pending and reserves the requested quantity until payment
    or expiry.
    """
    user_id = user.id
    existing = await _find_duplicate_booking(db, user_id, idem_key)
    if existing is not None:
        _ensure_same_request(payload, existing)
        return existing

    row = (
        await db.execute(
            select(TicketTier, func.now().label("db_now"))
            .where(TicketTier.id == payload.tier_id)
            .with_for_update()
        )
    ).first()
    if row is None:
        raise NotFoundError("Ticket is not found")
    tier, db_now = row

    # Recheck after acquiring the tier lock to serialize concurrent requests.
    existing = await _find_duplicate_booking(db, user_id, idem_key)
    if existing is not None:
        _ensure_same_request(payload, existing)
        return existing

    # Expire stale pending bookings only after locking TicketTier to preserve
    # the global lock order (TicketTier before Booking) and avoid deadlocks.
    released_qty = await _expire_stale_pending_booking(db, user_id, tier.id)
    if released_qty:
        tier.sold -= released_qty

    if await _find_pending_booking(db, user_id, payload.tier_id) is not None:
        raise ConflictError("There is an existing booking in pending")

    event = await db.scalar(
        select(Event)
        .where(Event.id == tier.event_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if event is None or event.status != EventStatus.PUBLISHED:
        raise NotFoundError("Event is not found")
    if event.start_at <= db_now:
        raise ConflictError("Cannot book tickets for an event that has already started")

    if tier.sold + payload.qty > tier.quota:
        raise ConflictError("Not enough quota available")

    await db.execute(select(User.id).where(User.id == user_id).with_for_update())
    held = await _tickets_held(db, user_id, tier.event_id)

    if held + payload.qty > settings.max_booking_per_user:
        raise ConflictError(
            f"Limit is {settings.max_booking_per_user} tickets per event, "
            f"you already hold {held}"
        )

    tier.sold += payload.qty
    total_amount = payload.qty * tier.price
    booking = Booking(
        user_id=user_id,
        tier_id=tier.id,
        qty=payload.qty,
        total_amount=total_amount,
        status=BookingStatus.PAID if total_amount == 0 else BookingStatus.PENDING,
        expires_at=db_now + timedelta(minutes=settings.booking_expire_minutes),
        idem_key=idem_key,
    )

    db.add(booking)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        existing = await _find_duplicate_booking(db, user_id, idem_key)
        if existing is not None:
            _ensure_same_request(payload, existing)
            return existing
        if (
            await _find_pending_booking(db, user_id, payload.tier_id, active_only=False)
            is not None
        ):
            raise ConflictError("There is an existing booking in pending") from None
        raise
    await db.refresh(booking)
    return booking


async def list_user_bookings(
    db: AsyncSession, user: User, params: BookingListParams
) -> tuple[list[Booking], str | None]:
    """List bookings owned by the user with optional status filtering and pagination."""
    stmt = select(Booking).where(Booking.user_id == user.id)
    if params.status is not None:
        stmt = stmt.where(Booking.status == params.status)
    return await paginate(
        db,
        stmt,
        sort_col=Booking.created_at,
        id_col=Booking.id,
        limit=params.limit,
        cursor=params.cursor,
        desc=params.order == "desc",
    )


async def cancel_booking(
    db: AsyncSession, booking_id: UUID, owner_id: UUID | None
) -> Booking:
    """Cancel a pending booking and atomically release its reserved tickets.

    owner_id limits cancellation to the user's own booking. Passing None
    allows cancellation by an authorized admin.
    """
    conditions = [Booking.id == booking_id]
    if owner_id is not None:
        conditions.append(Booking.user_id == owner_id)

    # Lock the tier before updating the booking to keep lock order consistent
    # across create_booking, cancel_booking, and expire_bookings.
    tier_id = await db.scalar(select(Booking.tier_id).where(*conditions))
    if tier_id is None:
        raise NotFoundError("Booking not found")

    await db.execute(
        select(TicketTier.id).where(TicketTier.id == tier_id).with_for_update()
    )

    row = (
        await db.execute(
            update(Booking)
            .where(
                *conditions,
                Booking.status == BookingStatus.PENDING,
            )
            .values(status=BookingStatus.CANCELLED)
            .returning(Booking.tier_id, Booking.qty)
        )
    ).first()

    if row is None:
        booking = await db.scalar(select(Booking).where(*conditions))
        if booking is None:
            raise NotFoundError("Booking not found")
        raise ConflictError(f"Cannot cancel a booking that is {booking.status}")

    _, qty = row
    await db.execute(
        update(TicketTier)
        .where(TicketTier.id == tier_id)
        .values(sold=TicketTier.sold - qty)
    )
    await db.commit()
    return (
        await db.execute(select(Booking).where(Booking.id == booking_id))
    ).scalar_one()
