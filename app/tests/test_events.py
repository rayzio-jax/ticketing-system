from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Event, User
from app.models.event import EventStatus


@pytest.mark.asyncio
async def test_create_event_requires_admin(
    client: AsyncClient, customer: User, auth_headers: Callable[[UUID], dict[str, str]]
) -> None:
    payload = {
        "name": "New Concert",
        "venue": "Main Hall",
        "start_at": (datetime.now(UTC) + timedelta(days=10)).isoformat(),
    }

    anonymous = await client.post("/api/v1/events", json=payload)
    customer_response = await client.post(
        "/api/v1/events", json=payload, headers=auth_headers(customer.id)
    )

    assert anonymous.status_code == 401
    assert customer_response.status_code == 403


@pytest.mark.asyncio
async def test_admin_can_create_event(
    client: AsyncClient, admin: User, auth_headers: Callable[[UUID], dict[str, str]]
) -> None:
    response = await client.post(
        "/api/v1/events",
        json={
            "name": "New Concert",
            "venue": "Main Hall",
            "start_at": (datetime.now(UTC) + timedelta(days=10)).isoformat(),
        },
        headers=auth_headers(admin.id),
    )

    assert response.status_code == 201
    assert response.json()["name"] == "New Concert"
    assert response.json()["status"] == "draft"


@pytest.mark.asyncio
async def test_create_event_rejects_past_start_time(
    client: AsyncClient, admin: User, auth_headers: Callable[[UUID], dict[str, str]]
) -> None:
    response = await client.post(
        "/api/v1/events",
        json={
            "name": "Past Concert",
            "venue": "Main Hall",
            "start_at": (datetime.now(UTC) - timedelta(days=1)).isoformat(),
        },
        headers=auth_headers(admin.id),
    )

    assert response.status_code == 422


@pytest.mark.asyncio
async def test_public_cannot_read_draft_event(
    client: AsyncClient,
    draft_event: Event,
    admin: User,
    auth_headers: Callable[[UUID], dict[str, str]],
) -> None:
    public_response = await client.get(f"/api/v1/events/{draft_event.id}")
    admin_response = await client.get(
        f"/api/v1/events/{draft_event.id}",
        headers=auth_headers(admin.id),
    )

    assert public_response.status_code == 404
    assert admin_response.status_code == 200
    assert admin_response.json()["id"] == str(draft_event.id)
    assert admin_response.json()["tiers"] == []


@pytest.mark.asyncio
async def test_list_events_uses_cursor_pagination(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    start = datetime.now(UTC) + timedelta(days=20)
    events = [
        Event(
            name=f"Concert {index}",
            venue="Main Hall",
            status=EventStatus.PUBLISHED,
            start_at=start + timedelta(days=index),
        )
        for index in range(3)
    ]
    db_session.add_all(events)
    await db_session.flush()

    first_page = await client.get("/api/v1/events?limit=2&order=asc")
    cursor = first_page.json()["next_cursor"]
    second_page = await client.get(
        "/api/v1/events", params={"limit": 2, "order": "asc", "cursor": cursor}
    )

    assert first_page.status_code == 200
    assert len(first_page.json()["data"]) == 2
    assert cursor is not None
    assert second_page.status_code == 200
    assert len(second_page.json()["data"]) == 1
    assert second_page.json()["next_cursor"] is None
    assert {
        item["id"] for item in first_page.json()["data"] + second_page.json()["data"]
    } == {str(event.id) for event in events}


@pytest.mark.asyncio
async def test_list_events_rejects_invalid_cursor(client: AsyncClient) -> None:
    response = await client.get("/api/v1/events?cursor=not-a-valid-cursor")

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"


@pytest.mark.asyncio
async def test_update_event_enforces_valid_status_transitions(
    client: AsyncClient,
    draft_event: Event,
    admin: User,
    auth_headers: Callable[[UUID], dict[str, str]],
) -> None:
    headers = auth_headers(admin.id)
    publish_response = await client.patch(
        f"/api/v1/events/{draft_event.id}",
        json={"status": "published"},
        headers=headers,
    )
    end_response = await client.patch(
        f"/api/v1/events/{draft_event.id}",
        json={"status": "ended"},
        headers=headers,
    )
    invalid_transition = await client.patch(
        f"/api/v1/events/{draft_event.id}",
        json={"status": "published"},
        headers=headers,
    )

    assert publish_response.status_code == 200
    assert publish_response.json()["status"] == "published"
    assert end_response.status_code == 200
    assert end_response.json()["status"] == "ended"
    assert invalid_transition.status_code == 409


@pytest.mark.asyncio
async def test_event_update_rejects_null_fields(
    client: AsyncClient,
    draft_event: Event,
    admin: User,
    auth_headers: Callable[[UUID], dict[str, str]],
) -> None:
    response = await client.patch(
        f"/api/v1/events/{draft_event.id}",
        json={"name": None},
        headers=auth_headers(admin.id),
    )

    assert response.status_code == 422


@pytest.mark.asyncio
async def test_event_get_rejects_invalid_uuid(client: AsyncClient) -> None:
    response = await client.get(f"/api/v1/events/{uuid4()}")
    assert response.status_code == 404
