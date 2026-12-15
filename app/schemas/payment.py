from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict

from app.models.payment import PaymentStatus


class PaymentActionResponse(BaseModel):
    action: str | None = None
    url_type: str | None = None
    method: str | None = None
    url: str | None = None
    qr_code: str | None = None


class PaymentResponse(BaseModel):
    id: UUID
    booking_id: UUID
    amount: int
    status: PaymentStatus
    provider_ref: str | None
    checkout_url: str | None
    provider_status: str | None
    actions: list[PaymentActionResponse]


class XenditInvoiceCallback(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: str
    external_id: str
    payment_method: str
    status: str
    amount: int
    paid_amount: int
    paid_at: datetime

    def callback_payload(self) -> dict[str, Any]:
        return self.model_dump(mode="json")


class XenditPaymentData(BaseModel):
    model_config = ConfigDict(extra="allow")

    reference_id: UUID
    payment_request_id: str
    status: str
    request_amount: float


class XenditPaymentWebhook(BaseModel):
    model_config = ConfigDict(extra="allow")

    event: Literal["payment.capture", "payment.authorization", "payment.failure"]
    data: XenditPaymentData

    def callback_payload(self) -> dict[str, Any]:
        return self.model_dump(mode="json")
