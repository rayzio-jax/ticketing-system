from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models import Booking, Event, TicketTier, User
from app.models.booking import BookingStatus
from app.services import booking_service


def _booking_payload(tier_id: int, qty: int = 2) -> dict[str, int]:
    return {"tier_id": tier_id, "qty": qty}


@pytest.mark.asyncio
async def test_create_booking_reserves_tickets(
    client: AsyncClient,
    ticket_tier: TicketTier,
    customer_headers,
) -> None:
    response = await client.post(
        "/api/v1/bookings",
        json=_booking_payload(ticket_tier.id),
        headers={
            **customer_headers,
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
    ticket_tier: TicketTier,
    customer_headers,
) -> None:
    headers = {
        **customer_headers,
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
    ticket_tier: TicketTier,
    customer_headers,
) -> None:
    headers = {
        **customer_headers,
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
async def test_same_idempotency_key_cannot_be_reused_for_another_tier(
    client: AsyncClient,
    published_event: Event,
    ticket_tier: TicketTier,
    make_tier: Callable[..., Awaitable[TicketTier]],
    customer_headers,
) -> None:
    other_tier = await make_tier(published_event, name="Balcony")
    headers = {
        **customer_headers,
        "Idempotency-Key": "booking-key-other-tier",
    }

    first = await client.post(
        "/api/v1/bookings",
        json=_booking_payload(ticket_tier.id, qty=1),
        headers=headers,
    )
    retry = await client.post(
        "/api/v1/bookings",
        json=_booking_payload(other_tier.id, qty=1),
        headers=headers,
    )

    assert first.status_code == 201
    assert retry.status_code == 409
    assert ticket_tier.sold == 1
    assert other_tier.sold == 0


@pytest.mark.asyncio
async def test_different_key_cannot_create_second_pending_booking_for_tier(
    client: AsyncClient,
    ticket_tier: TicketTier,
    customer_headers,
) -> None:
    first = await client.post(
        "/api/v1/bookings",
        json=_booking_payload(ticket_tier.id),
        headers={
            **customer_headers,
            "Idempotency-Key": "booking-key-pending1",
        },
    )
    second = await client.post(
        "/api/v1/bookings",
        json=_booking_payload(ticket_tier.id),
        headers={
            **customer_headers,
            "Idempotency-Key": "booking-key-pending2",
        },
    )

    assert first.status_code == 201
    assert second.status_code == 409
    assert ticket_tier.sold == 2


@pytest.mark.asyncio
async def test_booking_rejects_quantity_above_per_request_limit(
    client: AsyncClient,
    ticket_tier: TicketTier,
    customer_headers,
) -> None:
    response = await client.post(
        "/api/v1/bookings",
        json=_booking_payload(ticket_tier.id, qty=11),
        headers={
            **customer_headers,
            "Idempotency-Key": "booking-over-request-limit",
        },
    )

    assert response.status_code == 422
    assert ticket_tier.sold == 0


@pytest.mark.asyncio
async def test_booking_rejects_total_above_user_event_limit(
    client: AsyncClient,
    published_event: Event,
    ticket_tier: TicketTier,
    make_tier: Callable[..., Awaitable[TicketTier]],
    customer_headers,
) -> None:
    other_tier = await make_tier(published_event, name="Balcony")
    headers = {
        **customer_headers,
        "Idempotency-Key": "booking-user-event-limit",
    }

    first = await client.post(
        "/api/v1/bookings",
        json=_booking_payload(ticket_tier.id, qty=6),
        headers=headers,
    )
    second = await client.post(
        "/api/v1/bookings",
        json=_booking_payload(other_tier.id, qty=5),
        headers={**customer_headers, "Idempotency-Key": "booking-limit-overflow"},
    )

    assert first.status_code == 201
    assert second.status_code == 409
    assert ticket_tier.sold == 6
    assert other_tier.sold == 0


@pytest.mark.asyncio
async def test_booking_allows_exact_user_event_limit_across_tiers(
    client: AsyncClient,
    published_event: Event,
    ticket_tier: TicketTier,
    make_tier: Callable[..., Awaitable[TicketTier]],
    customer_headers,
) -> None:
    other_tier = await make_tier(published_event, name="Balcony")

    first = await client.post(
        "/api/v1/bookings",
        json=_booking_payload(ticket_tier.id, qty=6),
        headers={
            **customer_headers,
            "Idempotency-Key": "booking-limit-exact-first",
        },
    )
    second = await client.post(
        "/api/v1/bookings",
        json=_booking_payload(other_tier.id, qty=4),
        headers={
            **customer_headers,
            "Idempotency-Key": "booking-limit-exact-second",
        },
    )

    assert first.status_code == 201
    assert second.status_code == 201
    assert ticket_tier.sold + other_tier.sold == 10


@pytest.mark.asyncio
async def test_booking_rejects_missing_tier(
    client: AsyncClient,
    ticket_tier: TicketTier,
    customer_headers,
) -> None:
    response = await client.post(
        "/api/v1/bookings",
        json=_booking_payload(ticket_tier.id + 1),
        headers={
            **customer_headers,
            "Idempotency-Key": "booking-missing-tier",
        },
    )

    assert response.status_code == 404
    assert ticket_tier.sold == 0


@pytest.mark.asyncio
async def test_booking_rejects_tier_for_unpublished_event(
    client: AsyncClient,
    draft_event: Event,
    make_tier: Callable[..., Awaitable[TicketTier]],
    customer_headers,
) -> None:
    tier = await make_tier(draft_event)

    response = await client.post(
        "/api/v1/bookings",
        json=_booking_payload(tier.id),
        headers={
            **customer_headers,
            "Idempotency-Key": "booking-draft-event",
        },
    )

    assert response.status_code == 404
    assert tier.sold == 0


@pytest.mark.asyncio
async def test_booking_expires_stale_pending_booking_before_creating_new_one(
    client: AsyncClient,
    db_session: AsyncSession,
    customer: User,
    ticket_tier: TicketTier,
    make_booking: Callable[..., Awaitable[Booking]],
    customer_headers,
) -> None:
    expired_booking = await make_booking(
        customer,
        ticket_tier,
        expires_at=datetime.now(UTC) - timedelta(minutes=1),
        idem_key="already-expired-booking",
    )

    response = await client.post(
        "/api/v1/bookings",
        json=_booking_payload(ticket_tier.id),
        headers={
            **customer_headers,
            "Idempotency-Key": "booking-after-expiry",
        },
    )

    assert response.status_code == 201
    await db_session.refresh(expired_booking)
    await db_session.refresh(ticket_tier)
    assert expired_booking.status == BookingStatus.EXPIRED
    assert response.json()["status"] == BookingStatus.PENDING
    assert ticket_tier.sold == 2


@pytest.mark.asyncio
async def test_booking_rejects_event_that_has_already_started(
    client: AsyncClient,
    db_session: AsyncSession,
    published_event: Event,
    ticket_tier: TicketTier,
    customer_headers,
) -> None:
    published_event.start_at = datetime.now(UTC) - timedelta(seconds=1)
    await db_session.flush()

    response = await client.post(
        "/api/v1/bookings",
        json=_booking_payload(ticket_tier.id),
        headers={
            **customer_headers,
            "Idempotency-Key": "booking-event-already-started",
        },
    )

    assert response.status_code == 409
    assert ticket_tier.sold == 0


@pytest.mark.asyncio
async def test_booking_rejects_insufficient_quota(
    client: AsyncClient,
    published_event: Event,
    make_tier: Callable[..., Awaitable[TicketTier]],
    customer_headers,
) -> None:
    tier = await make_tier(published_event, quota=1)
    response = await client.post(
        "/api/v1/bookings",
        json=_booking_payload(tier.id, qty=2),
        headers={
            **customer_headers,
            "Idempotency-Key": "booking-key-overquota",
        },
    )

    assert response.status_code == 409
    assert tier.sold == 0


@pytest.mark.asyncio
async def test_booking_requires_auth_and_idempotency_key(
    client: AsyncClient,
    ticket_tier: TicketTier,
    customer_headers,
) -> None:
    anonymous = await client.post(
        "/api/v1/bookings",
        json=_booking_payload(ticket_tier.id),
        headers={"Idempotency-Key": "booking-key-anonymous"},
    )
    missing_key = await client.post(
        "/api/v1/bookings",
        json=_booking_payload(ticket_tier.id),
        headers=customer_headers,
    )

    assert anonymous.status_code == 401
    assert missing_key.status_code == 422


@pytest.mark.asyncio
async def test_cancel_booking_releases_reserved_tickets(
    client: AsyncClient,
    ticket_tier: TicketTier,
    customer_headers,
) -> None:
    created = await client.post(
        "/api/v1/bookings",
        json=_booking_payload(ticket_tier.id),
        headers={
            **customer_headers,
            "Idempotency-Key": "booking-key-cancel",
        },
    )

    response = await client.patch(
        f"/api/v1/bookings/{created.json()['id']}/cancel",
        headers=customer_headers,
    )

    assert response.status_code == 200
    assert response.json()["status"] == "cancelled"
    assert ticket_tier.sold == 0


@pytest.mark.asyncio
async def test_user_cannot_cancel_another_users_booking(
    client: AsyncClient,
    customer: User,
    ticket_tier: TicketTier,
    auth_headers: Callable[[UUID], dict[str, str]],
    make_user: Callable[..., Awaitable[User]],
    make_booking: Callable[..., Awaitable[Booking]],
) -> None:
    other_user = await make_user(
        email="other-customer@example.com", password_hash="not-used"
    )
    booking = await make_booking(user=customer, tier=ticket_tier)
    ticket_tier.sold = 1

    response = await client.patch(
        f"/api/v1/bookings/{booking.id}/cancel",
        headers=auth_headers(other_user.id),
    )

    assert response.status_code == 404
    assert ticket_tier.sold == 1


@pytest.mark.asyncio
async def test_admin_can_cancel_another_users_booking(
    client: AsyncClient,
    customer: User,
    ticket_tier: TicketTier,
    make_booking: Callable[..., Awaitable[Booking]],
    admin_headers,
) -> None:
    booking = await make_booking(customer, ticket_tier)

    response = await client.patch(
        f"/api/v1/bookings/{booking.id}/cancel",
        headers=admin_headers,
    )

    assert response.status_code == 200
    assert response.json()["status"] == "cancelled"
    assert ticket_tier.sold == 0


@pytest.mark.asyncio
async def test_cancel_non_pending_booking_conflicts(
    client: AsyncClient,
    customer: User,
    ticket_tier: TicketTier,
    make_booking: Callable[..., Awaitable[Booking]],
    customer_headers,
) -> None:
    booking = await make_booking(customer, ticket_tier, status=BookingStatus.PAID)

    response = await client.patch(
        f"/api/v1/bookings/{booking.id}/cancel",
        headers=customer_headers,
    )

    assert response.status_code == 409
    assert ticket_tier.sold == 1


@pytest.mark.asyncio
async def test_list_bookings_filters_to_current_user_and_status(
    client: AsyncClient,
    customer: User,
    published_event: Event,
    ticket_tier: TicketTier,
    make_tier: Callable[..., Awaitable[TicketTier]],
    make_booking: Callable[..., Awaitable[Booking]],
    make_user: Callable[..., Awaitable[User]],
    customer_headers,
) -> None:
    second_tier = await make_tier(
        published_event, name="Balcony", price=120_000, quota=10
    )
    paid_booking = await make_booking(customer, ticket_tier, status=BookingStatus.PAID)
    await make_booking(customer, second_tier, status=BookingStatus.EXPIRED)
    other_user = await make_user(email="unrelated@example.com")
    await make_booking(other_user, ticket_tier, status=BookingStatus.PAID)

    response = await client.get(
        "/api/v1/bookings/me?status=paid",
        headers=customer_headers,
    )

    assert response.status_code == 200
    assert len(response.json()["data"]) == 1
    assert response.json()["data"][0]["id"] == str(paid_booking.id)


@pytest.mark.asyncio
async def test_create_booking_sets_expires_at_from_db_server_time(
    client: AsyncClient,
    db_session: AsyncSession,
    ticket_tier: TicketTier,
    customer_headers,
) -> None:
    db_now = await db_session.scalar(select(func.now()))
    assert db_now is not None

    response = await client.post(
        "/api/v1/bookings",
        json=_booking_payload(ticket_tier.id),
        headers={
            **customer_headers,
            "Idempotency-Key": "booking-key-server-time",
        },
    )

    assert response.status_code == 201
    expires_at = datetime.fromisoformat(response.json()["expires_at"])
    expected = db_now + timedelta(minutes=settings.booking_expire_minutes)
    assert abs((expires_at - expected).total_seconds()) < 5


@pytest.mark.asyncio
async def test_create_booking_expires_pending_at_exact_db_now_boundary(
    client: AsyncClient,
    db_session: AsyncSession,
    customer: User,
    ticket_tier: TicketTier,
    make_booking: Callable[..., Awaitable[Booking]],
    customer_headers,
) -> None:
    db_now = await db_session.scalar(select(func.now()))
    assert db_now is not None
    boundary_booking = await make_booking(
        customer,
        ticket_tier,
        expires_at=db_now,
        idem_key="boundary-expired-booking",
    )

    response = await client.post(
        "/api/v1/bookings",
        json=_booking_payload(ticket_tier.id),
        headers={
            **customer_headers,
            "Idempotency-Key": "booking-after-boundary",
        },
    )

    assert response.status_code == 201
    await db_session.refresh(boundary_booking)
    await db_session.refresh(ticket_tier)
    assert boundary_booking.status == BookingStatus.EXPIRED
    assert ticket_tier.sold == 2


@pytest.mark.asyncio
async def test_create_booking_integrity_error_fallback_handles_pending_row(
    client: AsyncClient,
    customer: User,
    ticket_tier: TicketTier,
    make_booking: Callable[..., Awaitable[Booking]],
    customer_headers,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await make_booking(
        customer,
        ticket_tier,
        expires_at=datetime.now(UTC) - timedelta(minutes=1),
        idem_key="unexpired-status-row",
    )

    async def _skip_expire(_db: AsyncSession, _user_id: UUID, _tier_id: int) -> int:
        return 0

    monkeypatch.setattr(booking_service, "_expire_stale_pending_booking", _skip_expire)

    response = await client.post(
        "/api/v1/bookings",
        json=_booking_payload(ticket_tier.id),
        headers={
            **customer_headers,
            "Idempotency-Key": "booking-integrity-fallback",
        },
    )

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "conflict"
    assert (
        response.json()["error"]["message"] == "There is an existing booking in pending"
    )
