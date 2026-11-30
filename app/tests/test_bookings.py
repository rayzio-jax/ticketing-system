import asyncio
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from httpx import AsyncClient
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.models import Booking, Event, TicketTier, User
from app.models.booking import BookingStatus
from app.models.event import EventStatus
from app.schemas.booking import BookingRequest
from app.services import booking_service


def _booking_payload(tier_id: int, qty: int = 2) -> dict[str, int]:
    return {"tier_id": tier_id, "qty": qty}


@pytest.mark.asyncio
async def test_create_booking_reserves_tickets(
    client: AsyncClient,
    customer: User,
    ticket_tier: TicketTier,
    auth_headers: Callable[[UUID], dict[str, str]],
) -> None:
    response = await client.post(
        "/api/v1/bookings",
        json=_booking_payload(ticket_tier.id),
        headers={
            **auth_headers(customer.id),
            "Idempotency-Key": "booking-key-001",
        },
    )

    assert response.status_code == 201
    assert response.json()["status"] == "pending"
    assert response.json()["total_amount"] == 200_000
    assert ticket_tier.sold == 2


@pytest.mark.asyncio
async def test_same_idempotency_key_replays_booking(
    client: AsyncClient,
    customer: User,
    ticket_tier: TicketTier,
    auth_headers: Callable[[UUID], dict[str, str]],
) -> None:
    headers = {
        **auth_headers(customer.id),
        "Idempotency-Key": "booking-key-replay",
    }
    payload = _booking_payload(ticket_tier.id)

    first = await client.post("/api/v1/bookings", json=payload, headers=headers)
    retry = await client.post("/api/v1/bookings", json=payload, headers=headers)

    assert first.status_code == 201
    assert retry.status_code == 201
    assert retry.json()["id"] == first.json()["id"]
    assert ticket_tier.sold == 2


@pytest.mark.asyncio
async def test_same_idempotency_key_with_different_payload_conflicts(
    client: AsyncClient,
    customer: User,
    ticket_tier: TicketTier,
    auth_headers: Callable[[UUID], dict[str, str]],
) -> None:
    headers = {
        **auth_headers(customer.id),
        "Idempotency-Key": "booking-key-payload",
    }
    first = await client.post(
        "/api/v1/bookings",
        json=_booking_payload(ticket_tier.id, qty=2),
        headers=headers,
    )
    retry = await client.post(
        "/api/v1/bookings",
        json=_booking_payload(ticket_tier.id, qty=3),
        headers=headers,
    )

    assert first.status_code == 201
    assert retry.status_code == 409
    assert ticket_tier.sold == 2


@pytest.mark.asyncio
async def test_different_key_cannot_create_second_pending_booking_for_tier(
    client: AsyncClient,
    customer: User,
    ticket_tier: TicketTier,
    auth_headers: Callable[[UUID], dict[str, str]],
) -> None:
    first = await client.post(
        "/api/v1/bookings",
        json=_booking_payload(ticket_tier.id),
        headers={
            **auth_headers(customer.id),
            "Idempotency-Key": "booking-key-pending1",
        },
    )
    second = await client.post(
        "/api/v1/bookings",
        json=_booking_payload(ticket_tier.id),
        headers={
            **auth_headers(customer.id),
            "Idempotency-Key": "booking-key-pending2",
        },
    )

    assert first.status_code == 201
    assert second.status_code == 409
    assert ticket_tier.sold == 2


@pytest.mark.asyncio
async def test_booking_rejects_insufficient_quota(
    client: AsyncClient,
    customer: User,
    ticket_tier: TicketTier,
    auth_headers: Callable[[UUID], dict[str, str]],
) -> None:
    response = await client.post(
        "/api/v1/bookings",
        json=_booking_payload(ticket_tier.id, qty=11),
        headers={
            **auth_headers(customer.id),
            "Idempotency-Key": "booking-key-overquota",
        },
    )

    assert response.status_code == 409
    assert ticket_tier.sold == 0


@pytest.mark.asyncio
async def test_booking_requires_auth_and_idempotency_key(
    client: AsyncClient,
    customer: User,
    ticket_tier: TicketTier,
    auth_headers: Callable[[UUID], dict[str, str]],
) -> None:
    anonymous = await client.post(
        "/api/v1/bookings",
        json=_booking_payload(ticket_tier.id),
        headers={"Idempotency-Key": "booking-key-anonymous"},
    )
    missing_key = await client.post(
        "/api/v1/bookings",
        json=_booking_payload(ticket_tier.id),
        headers=auth_headers(customer.id),
    )

    assert anonymous.status_code == 401
    assert missing_key.status_code == 422


@pytest.mark.asyncio
async def test_cancel_booking_releases_reserved_tickets(
    client: AsyncClient,
    customer: User,
    ticket_tier: TicketTier,
    auth_headers: Callable[[UUID], dict[str, str]],
) -> None:
    created = await client.post(
        "/api/v1/bookings",
        json=_booking_payload(ticket_tier.id),
        headers={
            **auth_headers(customer.id),
            "Idempotency-Key": "booking-key-cancel",
        },
    )

    response = await client.patch(
        f"/api/v1/bookings/{created.json()['id']}/cancel",
        headers=auth_headers(customer.id),
    )

    assert response.status_code == 200
    assert response.json()["status"] == "cancelled"
    assert ticket_tier.sold == 0


@pytest.mark.asyncio
async def test_user_cannot_cancel_another_users_booking(
    client: AsyncClient,
    db_session: AsyncSession,
    customer: User,
    ticket_tier: TicketTier,
    auth_headers: Callable[[UUID], dict[str, str]],
) -> None:
    other_user = User(
        email="other-customer@example.com",
        password_hash="not-used",
    )
    db_session.add(other_user)
    await db_session.flush()
    booking = Booking(
        user_id=customer.id,
        tier_id=ticket_tier.id,
        qty=1,
        total_amount=ticket_tier.price,
        status=BookingStatus.PENDING,
        expires_at=datetime.now(UTC) + timedelta(minutes=10),
        idem_key="owner-only-booking",
    )
    ticket_tier.sold = 1
    db_session.add(booking)
    await db_session.flush()

    response = await client.patch(
        f"/api/v1/bookings/{booking.id}/cancel",
        headers=auth_headers(other_user.id),
    )

    assert response.status_code == 404
    assert ticket_tier.sold == 1


@pytest.mark.asyncio
async def test_admin_can_cancel_another_users_booking(
    client: AsyncClient,
    db_session: AsyncSession,
    customer: User,
    admin: User,
    ticket_tier: TicketTier,
    auth_headers: Callable[[UUID], dict[str, str]],
) -> None:
    booking = Booking(
        user_id=customer.id,
        tier_id=ticket_tier.id,
        qty=1,
        total_amount=ticket_tier.price,
        status=BookingStatus.PENDING,
        expires_at=datetime.now(UTC) + timedelta(minutes=10),
        idem_key="admin-cancel-booking",
    )
    ticket_tier.sold = 1
    db_session.add(booking)
    await db_session.flush()

    response = await client.patch(
        f"/api/v1/bookings/{booking.id}/cancel",
        headers=auth_headers(admin.id),
    )

    assert response.status_code == 200
    assert response.json()["status"] == "cancelled"
    assert ticket_tier.sold == 0


@pytest.mark.asyncio
async def test_cancel_non_pending_booking_conflicts(
    client: AsyncClient,
    db_session: AsyncSession,
    customer: User,
    ticket_tier: TicketTier,
    auth_headers: Callable[[UUID], dict[str, str]],
) -> None:
    booking = Booking(
        user_id=customer.id,
        tier_id=ticket_tier.id,
        qty=1,
        total_amount=ticket_tier.price,
        status=BookingStatus.PAID,
        expires_at=datetime.now(UTC) - timedelta(minutes=1),
        idem_key="paid-booking",
    )
    ticket_tier.sold = 1
    db_session.add(booking)
    await db_session.flush()

    response = await client.patch(
        f"/api/v1/bookings/{booking.id}/cancel",
        headers=auth_headers(customer.id),
    )

    assert response.status_code == 409
    assert ticket_tier.sold == 1


@pytest.mark.asyncio
async def test_list_bookings_filters_to_current_user_and_status(
    client: AsyncClient,
    db_session: AsyncSession,
    customer: User,
    published_event: Event,
    ticket_tier: TicketTier,
    auth_headers: Callable[[UUID], dict[str, str]],
) -> None:
    second_tier = TicketTier(
        event_id=published_event.id,
        name="Balcony",
        price=120_000,
        quota=10,
    )
    db_session.add(second_tier)
    await db_session.flush()
    bookings = [
        Booking(
            user_id=customer.id,
            tier_id=ticket_tier.id,
            qty=1,
            total_amount=ticket_tier.price,
            status=BookingStatus.PAID,
            expires_at=datetime.now(UTC),
            idem_key=f"list-paid-{uuid4()}",
        ),
        Booking(
            user_id=customer.id,
            tier_id=second_tier.id,
            qty=1,
            total_amount=second_tier.price,
            status=BookingStatus.EXPIRED,
            expires_at=datetime.now(UTC),
            idem_key=f"list-expired-{uuid4()}",
        ),
    ]
    other_user = User(email="unrelated@example.com", password_hash="unused")
    db_session.add_all([*bookings, other_user])
    await db_session.flush()
    db_session.add(
        Booking(
            user_id=other_user.id,
            tier_id=ticket_tier.id,
            qty=1,
            total_amount=ticket_tier.price,
            status=BookingStatus.PAID,
            expires_at=datetime.now(UTC),
            idem_key="other-user-booking",
        )
    )
    await db_session.flush()

    response = await client.get(
        "/api/v1/bookings/me?status=paid",
        headers=auth_headers(customer.id),
    )

    assert response.status_code == 200
    assert len(response.json()["data"]) == 1
    assert response.json()["data"][0]["id"] == str(bookings[0].id)


@pytest.mark.asyncio
async def test_concurrent_bookings_never_exceed_tier_quota(
    engine: AsyncEngine,
) -> None:
    Session = async_sessionmaker(engine, expire_on_commit=False)

    async with Session() as setup_session:
        event = Event(
            name="Concurrent Booking Event",
            venue="Test Arena",
            status=EventStatus.PUBLISHED,
            start_at=datetime.now(UTC) + timedelta(days=30),
        )
        setup_session.add(event)
        await setup_session.flush()

        tier = TicketTier(
            event_id=event.id,
            name="Limited",
            price=100_000,
            quota=10,
            sold=0,
        )
        setup_session.add(tier)
        await setup_session.flush()

        users = [
            User(
                email=f"concurrent-user-{index}@example.com",
                password_hash="unused",
            )
            for index in range(20)
        ]
        setup_session.add_all(users)
        await setup_session.commit()
        event_id = event.id
        tier_id = tier.id
        user_ids = [user.id for user in users]

    async def create_concurrently(index: int):
        async with Session() as db:
            user = await db.get(User, user_ids[index])
            assert user is not None
            try:
                return await booking_service.create_booking(
                    db,
                    user,
                    f"concurrent-booking-{index}",
                    BookingRequest(tier_id=tier_id, qty=1),
                )
            except Exception as exc:
                return exc

    results = await asyncio.gather(*(create_concurrently(index) for index in range(20)))
    successes = [result for result in results if isinstance(result, Booking)]
    failures = [result for result in results if not isinstance(result, Booking)]

    async with Session() as verify_session:
        final_tier = await verify_session.get(TicketTier, tier_id)
        assert final_tier is not None
        booking_count = await verify_session.scalar(
            select(func.count()).select_from(Booking).where(Booking.tier_id == tier_id)
        )

        assert len(successes) == 10
        assert len(failures) == 10
        assert booking_count == 10
        assert final_tier.sold == 10

    async with Session() as cleanup_session:
        await cleanup_session.execute(delete(Booking).where(Booking.tier_id == tier_id))
        await cleanup_session.execute(
            delete(TicketTier).where(TicketTier.id == tier_id)
        )
        await cleanup_session.execute(delete(Event).where(Event.id == event_id))
        await cleanup_session.execute(delete(User).where(User.id.in_(user_ids)))
        await cleanup_session.commit()
