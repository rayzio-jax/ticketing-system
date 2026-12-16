import asyncio
from typing import cast

import xendit
from xendit.apis import InvoiceApi, PaymentRequestApi
from xendit.invoice.model import CreateInvoiceRequest
from xendit.invoice.model import Invoice as XenditInvoice
from xendit.invoice.model.invoice import InvoiceItem

from app.core.config import settings
from app.core.exceptions import PaymentProviderError

xendit.set_api_key(settings.xendit_secret_key)
api_client = xendit.ApiClient()
invoice_api = InvoiceApi(api_client)
payment_request_api = PaymentRequestApi(api_client)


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
