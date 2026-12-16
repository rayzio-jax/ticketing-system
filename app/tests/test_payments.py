from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.exceptions import ConflictError
from app.models import Booking, Payment
from app.models.booking import BookingStatus
from app.models.payment import PaymentStatus


@pytest.mark.asyncio
async def test_qris_adapter_uses_sdk_models_and_xendit_idempotency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.integrations import xendit

    calls: list[dict[str, Any]] = []

    def create_request(**kwargs: Any) -> SimpleNamespace:
        calls.append(kwargs)
        return SimpleNamespace(id="pr-sample-request")

    monkeypatch.setattr(
        xendit.payment_request_api,
        "create_payment_request",
        create_request,
    )

    response = await xendit.create_qris_payment_request(
        reference_id="0c8f4e3e-fb81-4cf8-b493-7cbf69d765a3",
        amount=125_000,
        description="Ticket booking",
        idempotency_key="0c8f4e3e-fb81-4cf8-b493-7cbf69d765a3",
    )

    request = calls[0]["payment_request_parameters"]
    assert response.id == "pr-sample-request"
    assert calls[0]["idempotency_key"] == "0c8f4e3e-fb81-4cf8-b493-7cbf69d765a3"
    assert request.amount == 125_000
    assert str(request.currency) == "IDR"
    assert str(request.payment_method.type) == "QR_CODE"
    assert str(request.payment_method.qr_code.channel_code) == "QRIS"


@pytest.mark.asyncio
async def test_payment_link_adapter_uses_invoice_sdk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.integrations import xendit

    calls: list[dict[str, Any]] = []

    def create_invoice(**kwargs: Any) -> SimpleNamespace:
        calls.append(kwargs)
        return SimpleNamespace(
            id="invoice-sample",
            external_id="payment-sample",
            invoice_url="https://checkout.example/invoice-sample",
        )

    monkeypatch.setattr(xendit.invoice_api, "create_invoice", create_invoice)

    response = await xendit.create_payment_link(
        item_name="General admission",
        item_quantity=1,
        item_id="booking-sample",
        external_id="payment-sample",
        amount=125_000,
        description="Ticket booking",
    )

    request = calls[0]["create_invoice_request"]
    assert response.id == "invoice-sample"
    assert response.invoice_url == "https://checkout.example/invoice-sample"
    assert request.external_id == "payment-sample"
    assert request.amount == 125_000
    assert request.currency == "IDR"
    assert request.should_send_email is False
    assert request.items[0].price == 125_000


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("provider_status", "payment_status", "booking_status"),
    [
        ("PENDING", PaymentStatus.PENDING, BookingStatus.PENDING),
        ("PAID", PaymentStatus.SUCCESS, BookingStatus.PAID),
        ("SETTLED", PaymentStatus.SUCCESS, BookingStatus.PAID),
        ("EXPIRED", PaymentStatus.FAILED, BookingStatus.PENDING),
    ],
)
async def test_xendit_invoice_status_mapping(
    provider_status: str,
    payment_status: PaymentStatus,
    booking_status: BookingStatus,
) -> None:
    from app.services import payment_service

    booking = Booking(status=BookingStatus.PENDING)
    payment = Payment(status=PaymentStatus.PENDING)

    await payment_service._apply_provider_status(booking, payment, provider_status)

    assert payment.status == payment_status
    assert booking.status == booking_status


@pytest.mark.asyncio
async def test_unknown_xendit_invoice_status_is_rejected() -> None:
    from app.services import payment_service

    booking = Booking(status=BookingStatus.PENDING)
    payment = Payment(status=PaymentStatus.PENDING)

    with pytest.raises(ConflictError, match="unknown invoice status"):
        await payment_service._apply_provider_status(
            booking, payment, "UNKNOWN_ENUM_VALUE"
        )


def test_invoice_id_is_stored_as_provider_reference() -> None:
    from app.services import payment_service

    payment = Payment(
        id=UUID("0c8f4e3e-fb81-4cf8-b493-7cbf69d765a3"),
        amount=125_000,
    )
    invoice: Any = SimpleNamespace(
        id="inv-sample",
        external_id=str(payment.id),
        amount=125_000,
    )

    assert payment_service._validate_provider_request(payment, invoice) == "inv-sample"


@pytest.mark.asyncio
async def test_payment_retry_returns_existing_pending_xendit_request(
    client: AsyncClient,
    make_user: Callable[..., Awaitable[Any]],
    make_event: Callable[..., Awaitable[Any]],
    make_tier: Callable[..., Awaitable[Any]],
    make_booking: Callable[..., Awaitable[Booking]],
    auth_headers: Callable[[UUID], dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = await make_user()
    event = await make_event()
    tier = await make_tier(event)
    booking = await make_booking(user, tier)
    calls = {"create": 0, "get": 0}
    payment_reference = ""
    action = SimpleNamespace(
        action="PRESENT_TO_CUSTOMER",
        url_type="QR_CODE",
        method=None,
        url=None,
        qr_code="sample-qris-string",
    )

    async def create_request(**kwargs: object) -> SimpleNamespace:
        nonlocal payment_reference
        calls["create"] += 1
        payment_reference = str(kwargs["reference_id"])
        return SimpleNamespace(
            id="pr-sample-request",
            reference_id=payment_reference,
            amount=kwargs["amount"],
            status="REQUIRES_ACTION",
            actions=[action],
        )

    async def get_request(payment_request_id: str) -> SimpleNamespace:
        calls["get"] += 1
        assert payment_request_id == "pr-sample-request"
        return SimpleNamespace(
            id=payment_request_id,
            reference_id=payment_reference,
            amount=booking.total_amount,
            status="REQUIRES_ACTION",
            actions=[action],
        )

    monkeypatch.setattr(
        "app.services.payment_service.xendit.create_qris_payment_request",
        create_request,
    )
    monkeypatch.setattr(
        "app.services.payment_service.xendit.get_payment_request",
        get_request,
    )
    headers = auth_headers(user.id)

    first = await client.post(
        f"/api/v1/bookings/{booking.id}/payment",
        headers={**headers, "Idempotency-Key": "payment-attempt-01"},
    )
    assert first.status_code == 201, first.text

    retry = await client.post(
        f"/api/v1/bookings/{booking.id}/payment",
        headers={**headers, "Idempotency-Key": "payment-attempt-02"},
    )
    assert retry.status_code == 201, retry.text
    assert retry.json()["id"] == first.json()["id"]
    assert retry.json()["provider_ref"] == "pr-sample-request"
    assert retry.json()["actions"][0]["qr_code"] == "sample-qris-string"
    assert calls == {"create": 1, "get": 1}


@pytest.mark.asyncio
async def test_xendit_callback_is_saved_and_marks_booking_paid(
    client: AsyncClient,
    db_session: AsyncSession,
    make_user: Callable[..., Awaitable[Any]],
    make_event: Callable[..., Awaitable[Any]],
    make_tier: Callable[..., Awaitable[Any]],
    make_booking: Callable[..., Awaitable[Booking]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "xendit_webhook_token", "callback-secret")
    user = await make_user()
    event = await make_event()
    tier = await make_tier(event)
    booking = await make_booking(user, tier)
    payment = Payment(
        booking_id=booking.id,
        amount=booking.total_amount,
        status=PaymentStatus.PENDING,
        provider_ref="invoice-sample",
        idem_key="payment-attempt-webhook",
    )
    db_session.add(payment)
    await db_session.commit()
    await db_session.refresh(payment)
    external_reference = "invoice_123124123"
    payload = {
        "id": payment.provider_ref,
        "external_id": external_reference,
        "payment_method": "BANK_TRANSFER",
        "status": "PAID",
        "amount": payment.amount,
        "paid_amount": payment.amount,
        "paid_at": "2026-12-15T12:00:00Z",
    }

    response = await client.post(
        "/api/v1/payments/xendit/webhook",
        json=payload,
        headers={"x-callback-token": "callback-secret"},
    )

    assert response.status_code == 200, response.text
    await db_session.refresh(payment)
    await db_session.refresh(booking)
    assert payment.status == PaymentStatus.SUCCESS
    assert payment.callback_data is not None
    assert payment.callback_data.get("status") == "PAID"
    assert payment.callback_data.get("id") == "invoice-sample"
    assert payment.callback_data.get("external_id") == external_reference
    assert payment.callback_received_at is not None
    assert booking.status == BookingStatus.PAID


@pytest.mark.asyncio
async def test_xendit_callback_rejects_invalid_token(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "xendit_webhook_token", "callback-secret")
    response = await client.post(
        "/api/v1/payments/xendit/webhook",
        json={
            "id": "invoice-sample",
            "external_id": "00000000-0000-0000-0000-000000000000",
            "payment_method": "BANK_TRANSFER",
            "status": "PAID",
            "amount": 100000,
            "paid_amount": 100000,
            "paid_at": "2026-12-15T12:00:00Z",
        },
        headers={"x-callback-token": "wrong-token"},
    )

    assert response.status_code == 401


@pytest.mark.asyncio
async def test_xendit_callback_with_unknown_non_uuid_external_id_returns_not_found(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "xendit_webhook_token", "callback-secret")
    response = await client.post(
        "/api/v1/payments/xendit/webhook",
        json={
            "id": "invoice-sample",
            "external_id": "invoice-should-go-in-id",
            "status": "PAID",
            "amount": 100000,
        },
        headers={"x-callback-token": "callback-secret"},
    )

    assert response.status_code == 404
