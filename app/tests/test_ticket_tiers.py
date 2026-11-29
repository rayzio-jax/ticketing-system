from collections.abc import Callable
from uuid import UUID, uuid4

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Event, TicketTier, User


@pytest.mark.asyncio
async def test_create_tier_requires_admin(
    client: AsyncClient, customer: User, published_event: Event, auth_headers
) -> None:
    response = await client.post(
        f"/api/v1/events/{published_event.id}/tiers",
        json={"name": "Balcony", "price": 50_000, "quota": 20},
        headers=auth_headers(customer.id),
    )

    assert response.status_code == 403


@pytest.mark.asyncio
async def test_admin_can_create_tier(
    client: AsyncClient, admin: User, published_event: Event, auth_headers
) -> None:
    response = await client.post(
        f"/api/v1/events/{published_event.id}/tiers",
        json={"name": "balcony", "price": 50_000, "quota": 20},
        headers=auth_headers(admin.id),
    )

    assert response.status_code == 201
    assert response.json()["name"] == "Balcony"
    assert response.json()["available"] == 20
    assert "sold" not in response.json()


@pytest.mark.asyncio
async def test_duplicate_tier_name_is_conflict(
    client: AsyncClient,
    admin: User,
    published_event: Event,
    ticket_tier: TicketTier,
    auth_headers,
) -> None:
    response = await client.post(
        f"/api/v1/events/{published_event.id}/tiers",
        json={"name": "standard", "price": 120_000, "quota": 20},
        headers=auth_headers(admin.id),
    )

    assert response.status_code == 409


@pytest.mark.asyncio
async def test_update_tier_and_preserve_name_normalization(
    client: AsyncClient,
    admin: User,
    published_event: Event,
    ticket_tier: TicketTier,
    auth_headers: Callable[[UUID], dict[str, str]],
) -> None:
    response = await client.patch(
        f"/api/v1/events/{published_event.id}/tiers/{ticket_tier.id}",
        json={"name": "premium", "price": 150_000},
        headers=auth_headers(admin.id),
    )

    assert response.status_code == 200
    assert response.json()["name"] == "Premium"
    assert response.json()["price"] == 150_000


@pytest.mark.asyncio
async def test_cannot_reduce_quota_below_sold(
    client: AsyncClient,
    db_session: AsyncSession,
    admin: User,
    published_event: Event,
    ticket_tier: TicketTier,
    auth_headers: Callable[[UUID], dict[str, str]],
) -> None:
    ticket_tier.sold = 3
    await db_session.flush()

    response = await client.patch(
        f"/api/v1/events/{published_event.id}/tiers/{ticket_tier.id}",
        json={"quota": 2},
        headers=auth_headers(admin.id),
    )

    assert response.status_code == 409


@pytest.mark.asyncio
async def test_tier_must_belong_to_event(
    client: AsyncClient,
    admin: User,
    published_event: Event,
    ticket_tier: TicketTier,
    auth_headers: Callable[[UUID], dict[str, str]],
) -> None:
    response = await client.patch(
        f"/api/v1/events/{uuid4()}/tiers/{ticket_tier.id}",
        json={"price": 1},
        headers=auth_headers(admin.id),
    )

    assert response.status_code == 404


@pytest.mark.asyncio
async def test_public_cannot_read_tier_of_draft_event(
    client: AsyncClient,
    admin: User,
    draft_event: Event,
    auth_headers: Callable[[UUID], dict[str, str]],
) -> None:
    tier = TicketTier(
        event_id=draft_event.id,
        name="Hidden",
        price=10_000,
        quota=5,
    )
    # Add it using an admin request, then verify public visibility rules.
    created = await client.post(
        f"/api/v1/events/{draft_event.id}/tiers",
        json={"name": tier.name, "price": tier.price, "quota": tier.quota},
        headers=auth_headers(admin.id),
    )
    tier_id = created.json()["id"]

    public_response = await client.get(
        f"/api/v1/events/{draft_event.id}/tiers/{tier_id}"
    )
    admin_response = await client.get(
        f"/api/v1/events/{draft_event.id}/tiers/{tier_id}",
        headers=auth_headers(admin.id),
    )

    assert public_response.status_code == 404
    assert admin_response.status_code == 200
