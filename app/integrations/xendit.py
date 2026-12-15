import asyncio
from typing import cast

import xendit
from xendit.apis import PaymentRequestApi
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
payment_request_api = PaymentRequestApi(api_client)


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
