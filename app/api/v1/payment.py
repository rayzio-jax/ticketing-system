import hmac
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Header, status

from app.api.deps import CurrentUser, DbSession
from app.core.config import settings
from app.core.exceptions import ServiceUnavailableError, UnauthorizedError
from app.schemas.error import ErrorResponse
from app.schemas.payment import (
    PaymentResponse,
    XenditInvoiceCallback,
)
from app.services import payment_service

router = APIRouter(tags=["payments"])


@router.post(
    "/bookings/{booking_id}/pay",
    status_code=status.HTTP_201_CREATED,
    response_model=PaymentResponse,
    summary="Create or resume a QRIS payment",
    responses={
        401: {"model": ErrorResponse, "description": "Invalid or expired token"},
        404: {"model": ErrorResponse, "description": "Booking not found"},
        409: {
            "model": ErrorResponse,
            "description": "Booking cannot be paid or payment details conflict",
        },
        422: {
            "model": ErrorResponse,
            "description": "Invalid request or missing Idempotency-Key",
        },
        502: {"model": ErrorResponse, "description": "Xendit request failed"},
    },
)
async def create_payment(
    booking_id: UUID,
    user: CurrentUser,
    db: DbSession,
    idem_key: Annotated[
        str, Header(alias="Idempotency-Key", min_length=8, max_length=255)
    ],
) -> PaymentResponse:
    """Create a QRIS payment or return the existing active Xendit request."""
    return await payment_service.request_payment(db, idem_key, booking_id, user.id)


@router.post(
    "/payments/xendit/webhook",
    status_code=status.HTTP_200_OK,
    summary="Receive Xendit payment status callbacks",
    responses={
        401: {"model": ErrorResponse, "description": "Invalid callback token"},
        404: {"model": ErrorResponse, "description": "Payment not found"},
        409: {"model": ErrorResponse, "description": "Callback does not match payment"},
        503: {"model": ErrorResponse, "description": "Webhook token is not configured"},
    },
)
async def xendit_webhook(
    payload: XenditInvoiceCallback,
    db: DbSession,
    callback_token: Annotated[str | None, Header(alias="x-callback-token")] = None,
) -> dict[str, bool]:
    webhook_token = settings.xendit_webhook_token
    if not webhook_token:
        raise ServiceUnavailableError("Xendit webhook token is not configured")
    if callback_token is None or not hmac.compare_digest(callback_token, webhook_token):
        raise UnauthorizedError("Invalid Xendit callback token")

    await payment_service.handle_payment_webhook(db, payload)
    return {"received": True}
