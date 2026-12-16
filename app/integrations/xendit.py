import asyncio
import logging
from typing import cast

import xendit
from xendit.apis import InvoiceApi, PaymentRequestApi
from xendit.invoice.model import CreateInvoiceRequest
from xendit.invoice.model import Invoice as XenditInvoice
from xendit.invoice.model.invoice import InvoiceItem
from xendit.payment_request.model import (
    PaymentMethodParameters,
    PaymentMethodReusability,
    PaymentMethodType,
    PaymentRequestCaptureMethod,
    PaymentRequestCurrency,
    PaymentRequestParameters,
    QRCodeChannelCode,
    QRCodeParameters,
)
from xendit.payment_request.model import (
    PaymentRequest as XenditPaymentRequest,
)

from app.core.config import settings
from app.core.exceptions import PaymentProviderError

xendit.set_api_key(settings.xendit_secret_key)
api_client = xendit.ApiClient()
invoice_api = InvoiceApi(api_client)
payment_request_api = PaymentRequestApi(api_client)

logger = logging.getLogger(__name__)


async def create_payment_link(
    *,
    item_name: str,
    item_quantity: int,
    item_id: str,
    external_id: str,
    amount: int,
    description: str,
    invoice_duration: float | None = None,
    success_redirect_url: str | None = None,
    failure_redirect_url: str | None = None,
) -> XenditInvoice:
    logger.info("Creating payment link")
    request = cast(
        CreateInvoiceRequest,
        CreateInvoiceRequest(
            external_id=external_id,
            amount=float(amount),
            currency="IDR",
            description=description,
            invoice_duration=invoice_duration,
            should_send_email=False,
            success_redirect_url=success_redirect_url,
            failure_redirect_url=failure_redirect_url,
            items=[
                InvoiceItem(
                    name=item_name,
                    quantity=float(item_quantity),
                    price=float(amount) / item_quantity,
                    reference_id=item_id,
                )
            ],
        ),
    )
    try:
        return await asyncio.to_thread(
            invoice_api.create_invoice,
            create_invoice_request=request,
        )
    except xendit.XenditSdkException as exc:
        raise PaymentProviderError("Xendit payment link creation failed") from exc


async def get_payment_link(invoice_id: str) -> XenditInvoice:
    try:
        return await asyncio.to_thread(
            invoice_api.get_invoice_by_id,
            invoice_id=invoice_id,
        )
    except xendit.XenditSdkException as exc:
        raise PaymentProviderError("Xendit payment link lookup failed") from exc


async def find_payment_link_by_reference(
    external_id: str,
) -> XenditInvoice | None:
    try:
        invoices = await asyncio.to_thread(
            invoice_api.get_invoices,
            external_id=external_id,
            limit=2,
        )
    except xendit.XenditSdkException as exc:
        raise PaymentProviderError("Xendit payment link lookup failed") from exc

    if len(invoices) > 1:
        raise PaymentProviderError(
            "Xendit returned multiple payment links for one payment"
        )
    return invoices[0] if invoices else None


async def create_qris_payment_request(
    *,
    reference_id: str,
    amount: int,
    description: str,
    idempotency_key: str,
) -> XenditPaymentRequest:
    request = cast(
        PaymentRequestParameters,
        PaymentRequestParameters(
            currency=PaymentRequestCurrency("IDR"),
            reference_id=reference_id,
            amount=float(amount),
            payment_method=PaymentMethodParameters(
                type=PaymentMethodType("QR_CODE"),
                reusability=PaymentMethodReusability("ONE_TIME_USE"),
                qr_code=QRCodeParameters(channel_code=QRCodeChannelCode("QRIS")),
            ),
            description=description,
            capture_method=PaymentRequestCaptureMethod("AUTOMATIC"),
        ),
    )
    try:
        return await asyncio.to_thread(
            payment_request_api.create_payment_request,
            idempotency_key=idempotency_key,
            payment_request_parameters=request,
        )
    except xendit.XenditSdkException as exc:
        raise PaymentProviderError("Xendit payment request failed") from exc


async def get_payment_request(payment_request_id: str) -> XenditPaymentRequest:
    try:
        return await asyncio.to_thread(
            payment_request_api.get_payment_request_by_id,
            payment_request_id=payment_request_id,
        )
    except xendit.XenditSdkException as exc:
        raise PaymentProviderError("Xendit payment request lookup failed") from exc
