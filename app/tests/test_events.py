from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Event
from app.models.event import EventStatus


@pytest.mark.asyncio
async def test_create_event_requires_admin(
    client: AsyncClient, customer_headers
) -> None:
    payload = {
        "name": "New Concert",
        "venue": "Main Hall",
        "start_at": (datetime.now(UTC) + timedelta(days=10)).isoformat(),
    }

    anonymous = await client.post("/api/v1/events", json=payload)
    customer_response = await client.post(
        "/api/v1/events", json=payload, headers=customer_headers
    )

    assert anonymous.status_code == 401
    assert customer_response.status_code == 403


@pytest.mark.asyncio
async def test_admin_can_create_event(client: AsyncClient, admin_headers) -> None:
    response = await client.post(
        "/api/v1/events",
        json={
            "name": "New Concert",
            "venue": "Main Hall",
            "start_at": (datetime.now(UTC) + timedelta(days=10)).isoformat(),
        },
        headers=admin_headers,
    )

    assert response.status_code == 201
    assert response.json()["name"] == "New Concert"
    assert response.json()["status"] == "draft"


@pytest.mark.asyncio
async def test_create_duplicate_event_returns_conflict(
    client: AsyncClient, admin_headers
) -> None:
    payload = {
        "name": "Duplicate Concert",
        "venue": "Main Hall",
        "start_at": (datetime.now(UTC) + timedelta(days=10)).isoformat(),
    }

    first = await client.post("/api/v1/events", json=payload, headers=admin_headers)
    duplicate = await client.post("/api/v1/events", json=payload, headers=admin_headers)

    assert first.status_code == 201
    assert duplicate.status_code == 409
    assert duplicate.json()["error"]["message"] == "Event already exists"


@pytest.mark.asyncio
async def test_create_event_rejects_past_start_time(
    client: AsyncClient, admin_headers
) -> None:
    response = await client.post(
        "/api/v1/events",
        json={
            "name": "Past Concert",
            "venue": "Main Hall",
            "start_at": (datetime.now(UTC) - timedelta(days=1)).isoformat(),
        },
        headers=admin_headers,
    )

    assert response.status_code == 422


@pytest.mark.asyncio
@pytest.mark.parametrize("status", list(EventStatus))
async def test_event_detail_visibility_depends_on_status(
    client: AsyncClient,
    status: EventStatus,
    make_event,
    admin_headers,
) -> None:
    event = await make_event(status=status)

    public_response = await client.get(f"/api/v1/events/{event.id}")
    admin_response = await client.get(
        f"/api/v1/events/{event.id}",
        headers=admin_headers,
    )

    assert public_response.status_code == (
        200 if status == EventStatus.PUBLISHED else 404
    )
    assert admin_response.status_code == 200
    assert admin_response.json()["id"] == str(event.id)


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

    first_page = await client.get("/api/v1/events", params={"limit": 2, "order": "asc"})
    cursor = first_page.json()["next_cursor"]
    second_page = await client.get(
        "/api/v1/events", params={"limit": 2, "order": "asc", "cursor": cursor}
    )

    assert first_page.status_code == 200
    assert len(first_page.json()["data"]) == 2
    assert cursor is not None
    assert first_page.json()["next_cursor"] is not None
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
    client: AsyncClient, draft_event: Event, admin_headers
) -> None:
    publish_response = await client.patch(
        f"/api/v1/events/{draft_event.id}",
        json={"status": "published"},
        headers=admin_headers,
    )
    end_response = await client.patch(
        f"/api/v1/events/{draft_event.id}",
        json={"status": "ended"},
        headers=admin_headers,
    )
    invalid_transition = await client.patch(
        f"/api/v1/events/{draft_event.id}",
        json={"status": "published"},
        headers=admin_headers,
    )

    assert publish_response.status_code == 200
    assert publish_response.json()["status"] == "published"
    assert end_response.status_code == 200
    assert end_response.json()["status"] == "ended"
    assert invalid_transition.status_code == 409


@pytest.mark.asyncio
async def test_update_missing_event_returns_not_found(
    client: AsyncClient, admin_headers
) -> None:
    response = await client.patch(
        f"/api/v1/events/{uuid4()}",
        json={"name": "Missing Event"},
        headers=admin_headers,
    )

    assert response.status_code == 404


@pytest.mark.asyncio
async def test_event_update_rejects_null_fields(
    client: AsyncClient, draft_event: Event, admin_headers
) -> None:
    response = await client.patch(
        f"/api/v1/events/{draft_event.id}", json={"name": None}, headers=admin_headers
    )

    assert response.status_code == 422


@pytest.mark.asyncio
async def test_event_get_rejects_invalid_uuid(client: AsyncClient) -> None:
    response = await client.get(f"/api/v1/events/{uuid4()}")
    assert response.status_code == 404
