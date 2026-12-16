from collections.abc import Awaitable, Callable
from uuid import uuid4

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Event, TicketTier
from app.models.event import EventStatus


@pytest.mark.asyncio
async def test_create_tier_requires_admin(
    client: AsyncClient, published_event: Event, customer_headers
) -> None:
    response = await client.post(
        f"/api/v1/events/{published_event.id}/tiers",
        json={"name": "Balcony", "price": 50_000, "quota": 20},
        headers=customer_headers,
    )

    assert response.status_code == 403


@pytest.mark.asyncio
async def test_admin_can_create_tier(
    client: AsyncClient, published_event: Event, admin_headers
) -> None:
    response = await client.post(
        f"/api/v1/events/{published_event.id}/tiers",
        json={"name": "balcony", "price": 50_000, "quota": 20},
        headers=admin_headers,
    )

    assert response.status_code == 201
    assert response.json()["name"] == "Balcony"
    assert response.json()["available"] == 20
    assert "sold" not in response.json()


@pytest.mark.asyncio
async def test_duplicate_tier_name_is_conflict(
    ticket_tier: TicketTier,
    client: AsyncClient,
    published_event: Event,
    admin_headers,
) -> None:
    response = await client.post(
        f"/api/v1/events/{published_event.id}/tiers",
        json={"name": "standard", "price": 120_000, "quota": 20},
        headers=admin_headers,
    )

    assert response.status_code == 409
    assert (
        response.json()["error"]["message"]
        == "A tier with this name already exists for the event"
    )


@pytest.mark.asyncio
async def test_update_tier_and_preserve_name_normalization(
    client: AsyncClient, published_event: Event, ticket_tier: TicketTier, admin_headers
) -> None:
    response = await client.patch(
        f"/api/v1/events/{published_event.id}/tiers/{ticket_tier.id}",
        json={"name": "premium", "price": 150_000},
        headers=admin_headers,
    )

    assert response.status_code == 200
    assert response.json()["name"] == "Premium"
    assert response.json()["price"] == 150_000


@pytest.mark.asyncio
async def test_cannot_reduce_quota_below_sold(
    client: AsyncClient,
    db_session: AsyncSession,
    published_event: Event,
    ticket_tier: TicketTier,
    admin_headers,
) -> None:
    ticket_tier.sold = 3
    await db_session.flush()

    response = await client.patch(
        f"/api/v1/events/{published_event.id}/tiers/{ticket_tier.id}",
        json={"quota": 2},
        headers=admin_headers,
    )

    assert response.status_code == 409
    assert ticket_tier.sold == 3


@pytest.mark.asyncio
async def test_tier_must_belong_to_event(
    published_event: Event, client: AsyncClient, ticket_tier: TicketTier, admin_headers
) -> None:
    response = await client.patch(
        f"/api/v1/events/{uuid4()}/tiers/{ticket_tier.id}",
        json={"price": 1},
        headers=admin_headers,
    )

    assert response.status_code == 404


@pytest.mark.asyncio
async def test_update_missing_tier_returns_not_found(
    client: AsyncClient,
    published_event: Event,
    ticket_tier: TicketTier,
    admin_headers,
) -> None:
    response = await client.patch(
        f"/api/v1/events/{published_event.id}/tiers/{ticket_tier.id + 1}",
        json={"price": 1},
        headers=admin_headers,
    )

    assert response.status_code == 404


@pytest.mark.parametrize("status", list(EventStatus))
@pytest.mark.asyncio
async def test_tier_visibility_depends_on_event_status(
    client: AsyncClient,
    status: EventStatus,
    make_event,
    make_tier: Callable[..., Awaitable[TicketTier]],
    admin_headers,
) -> None:
    event = await make_event(status=status)
    tier = await make_tier(event)

    public_response = await client.get(
        f"/api/v1/events/{event.id}/tiers/{tier.id}"
    )
    admin_response = await client.get(
        f"/api/v1/events/{event.id}/tiers/{tier.id}", headers=admin_headers
    )

    assert public_response.status_code == (
        200 if status == EventStatus.PUBLISHED else 404
    )
    assert admin_response.status_code == 200
