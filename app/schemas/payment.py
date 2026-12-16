from datetime import datetime
from typing import Any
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
    status: str
    amount: int
    payment_method: str | None = None
    paid_amount: int | None = None
    paid_at: datetime | None = None

    def callback_payload(self) -> dict[str, Any]:
        return self.model_dump(mode="json")
