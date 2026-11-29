import pytest
from httpx import AsyncClient

from app.models import User


@pytest.mark.asyncio
async def test_register(client: AsyncClient) -> None:
    response = await client.post(
        "/api/v1/auth/register",
        json={
            "email": "new-user@example.com",
            "password": "secure-password-123",
        },
    )

    assert response.status_code == 201
    body = response.json()
    assert body["email"] == "new-user@example.com"
    assert body["role"] == "customer"
    assert "id" in body


@pytest.mark.asyncio
async def test_register_rejects_duplicate_email(client: AsyncClient) -> None:
    payload = {"email": "duplicate@example.com", "password": "secure-password-123"}

    first = await client.post("/api/v1/auth/register", json=payload)
    duplicate = await client.post("/api/v1/auth/register", json=payload)

    assert first.status_code == 201
    assert duplicate.status_code == 409
    assert duplicate.json()["error"]["message"] == "Email already registered"


@pytest.mark.asyncio
async def test_register_rejects_short_password(client: AsyncClient) -> None:
    response = await client.post(
        "/api/v1/auth/register",
        json={"email": "short-password@example.com", "password": "short"},
    )

    assert response.status_code == 422


@pytest.mark.asyncio
async def test_login_returns_access_and_refresh_tokens(
    client: AsyncClient, customer: User
) -> None:
    response = await client.post(
        "/api/v1/auth/login",
        json={
            "email": customer.email,
            "password": "test-password-123",
        },
    )

    assert response.status_code == 200
    assert response.json()["token_type"] == "bearer"
    assert response.json()["access_token"]
    assert response.json()["refresh_token"]


@pytest.mark.asyncio
async def test_login_rejects_invalid_credentials(client: AsyncClient) -> None:
    response = await client.post(
        "/api/v1/auth/login",
        json={"email": "missing@example.com", "password": "wrong-password"},
    )

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "invalid_credentials"


@pytest.mark.asyncio
async def test_refresh_token_and_get_current_user(
    client: AsyncClient, customer: User
) -> None:
    login_response = await client.post(
        "/api/v1/auth/login",
        json={
            "email": customer.email,
            "password": "test-password-123",
        },
    )
    refresh_response = await client.post(
        "/api/v1/auth/refresh",
        json={"refresh_token": login_response.json()["refresh_token"]},
    )
    access_token = refresh_response.json()["access_token"]
    me_response = await client.get(
        "/api/v1/auth/me",
        headers={"Authorization": f"Bearer {access_token}"},
    )

    assert refresh_response.status_code == 200
    assert me_response.status_code == 200
    assert me_response.json()["id"] == str(customer.id)


@pytest.mark.asyncio
async def test_refresh_rejects_access_token(
    client: AsyncClient, customer: User, auth_headers
) -> None:
    access_token = auth_headers(customer.id)["Authorization"].removeprefix("Bearer ")

    response = await client.post(
        "/api/v1/auth/refresh",
        json={"refresh_token": access_token},
    )

    assert response.status_code == 401
