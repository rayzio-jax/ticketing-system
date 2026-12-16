import logging
import math
from datetime import datetime
from decimal import Decimal
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from xendit.invoice.model import Invoice as XenditInvoice

from app.core.exceptions import ConflictError, NotFoundError, PaymentProviderError
from app.integrations import xendit
from app.models import Booking, Payment
from app.models.booking import BookingStatus
from app.models.payment import PaymentStatus
from app.schemas.payment import (
    PaymentResponse,
    XenditInvoiceCallback,
)

logger = logging.getLogger(__name__)

_ACTIVE_PROVIDER_STATUSES = {"PENDING"}
_SUCCESS_PROVIDER_STATUSES = {"PAID", "SETTLED"}
_FAILED_PROVIDER_STATUSES = {"EXPIRED"}
_UNKNOWN_PROVIDER_STATUS = "UNKNOWN_ENUM_VALUE"


async def _find_payment_by_key(
    db: AsyncSession, booking_id: UUID, idem_key: str
) -> Payment | None:
    return await db.scalar(
        select(Payment).where(
            Payment.booking_id == booking_id,
            Payment.idem_key == idem_key,
        )
    )


async def _find_pending_payment(db: AsyncSession, booking_id: UUID) -> Payment | None:
    return await db.scalar(
        select(Payment)
        .where(
            Payment.booking_id == booking_id,
            Payment.status == PaymentStatus.PENDING,
        )
        .order_by(Payment.created_at.desc())
        .limit(1)
    )


def _payment_response(
    payment: Payment, provider_request: XenditInvoice | None
) -> PaymentResponse:
    return PaymentResponse(
        id=payment.id,
        booking_id=payment.booking_id,
        amount=payment.amount,
        status=payment.status,
        provider_ref=payment.provider_ref,
        checkout_url=payment.checkout_url,
        provider_status=(
            str(provider_request.status) if provider_request is not None else None
        ),
        actions=[],
    )


def _validate_provider_request(
    payment: Payment, provider_request: XenditInvoice
) -> str:
    logger.info("Validating provider request")
    provider_id = provider_request.id
    reference_id = provider_request.external_id
    amount = provider_request.amount
    if (
        not provider_id
        or reference_id != str(payment.id)
        or amount is None
        or Decimal(str(amount)) != Decimal(payment.amount)
    ):
        raise ConflictError("Xendit payment details do not match this booking")
    return str(provider_id)


async def _apply_provider_status(
    booking: Booking,
    payment: Payment,
    provider_status: str,
) -> None:
    logger.info("Applying provider status to Payment")
    if provider_status in _SUCCESS_PROVIDER_STATUSES:
        payment.status = PaymentStatus.SUCCESS
        payment.paid_at = func.now()
        if booking.status == BookingStatus.PENDING:
            booking.status = BookingStatus.PAID
        elif booking.status != BookingStatus.PAID:
            logger.warning(
                "Xendit payment %s succeeded after booking %s became %s",
                payment.id,
                booking.id,
                booking.status,
            )
    elif provider_status in _FAILED_PROVIDER_STATUSES:
        if payment.status == PaymentStatus.PENDING:
            payment.status = PaymentStatus.FAILED
    elif provider_status not in _ACTIVE_PROVIDER_STATUSES:
        if provider_status == _UNKNOWN_PROVIDER_STATUS:
            raise ConflictError("Xendit returned an unknown invoice status")
        raise ConflictError("Xendit returned an unsupported payment status")


def _calculate_transaction_expires(now: datetime, booking_expires: datetime) -> int:
    expires = math.ceil((booking_expires - now).total_seconds())
    if expires <= 0:
        raise ConflictError("Booking has expired")
    return expires


async def _resume_payment(
    booking: Booking, payment: Payment, now: datetime
) -> tuple[Payment, XenditInvoice]:
    if not payment.provider_ref:
        logger.info("Creating new payment invoice")
        remaining_seconds = _calculate_transaction_expires(now, booking.expires_at)
        provider_request = await xendit.create_payment_link(
            external_id=str(payment.id),
            amount=payment.amount,
            description=f"Ticket booking {booking.id}",
            invoice_duration=float(remaining_seconds),
            item_id=str(booking.id),
            item_name=f"Booking: Tier {booking.tier_id}",
            item_quantity=booking.qty,
        )
    else:
        logger.info("Resuming preivous payment invoice")
        provider_request = await xendit.get_payment_link(payment.provider_ref)

    provider_ref = _validate_provider_request(payment, provider_request)
    if payment.provider_ref and payment.provider_ref != provider_ref:
        raise ConflictError("Xendit invoice reference does not match")
    payment.checkout_url = provider_request.invoice_url
    payment.provider_ref = provider_ref
    await _apply_provider_status(booking, payment, str(provider_request.status))
    return payment, provider_request


async def request_payment(
    db: AsyncSession,
    idem_key: str,
    booking_id: UUID,
    user_id: UUID,
) -> PaymentResponse:
    logger.info("Get Booking & current time info")
    row = (
        await db.execute(
            select(Booking, func.now().label("db_now"))
            .where(Booking.id == booking_id, Booking.user_id == user_id)
            .with_for_update()
        )
    ).first()
    if row is None:
        raise NotFoundError("Booking not found")
    booking, db_now = row

    logger.info("Check same payment key")
    same_key_payment = await _find_payment_by_key(db, booking_id, idem_key)
    if same_key_payment is not None:
        if same_key_payment.status != PaymentStatus.PENDING:
            logger.info("Return completed payment")
            return _payment_response(same_key_payment, None)
        same_key_payment, provider_request = await _resume_payment(
            booking, same_key_payment, db_now
        )
        await db.commit()
        logger.info("Return a previous incomplete payment")
        return _payment_response(same_key_payment, provider_request)

    logger.info("Find pending payment")
    pending_payment = await _find_pending_payment(db, booking_id)
    if pending_payment is not None:
        logger.info("Fetching previous payment info")
        pending_payment, provider_request = await _resume_payment(
            booking, pending_payment, db_now
        )
        if pending_payment.status == PaymentStatus.PENDING:
            await db.commit()
            logger.info("Return fetched PENDING payment")
            return _payment_response(pending_payment, provider_request)
        if pending_payment.status == PaymentStatus.SUCCESS:
            await db.commit()
            logger.info("Return fetched SUCCESS payment")
            return _payment_response(pending_payment, provider_request)
        await db.commit()

    if booking.status != BookingStatus.PENDING:
        raise ConflictError(f"Cannot pay a booking that is {booking.status}")
    if booking.total_amount <= 0:
        raise ConflictError("There is nothing to pay for this booking")
    if booking.expires_at <= db_now:
        raise ConflictError("Booking has expired")

    logger.info("Initiate Payment object")
    payment = Payment(
        booking_id=booking_id,
        amount=booking.total_amount,
        status=PaymentStatus.PENDING,
        idem_key=idem_key,
    )
    db.add(payment)
    try:
        await db.flush()
        await db.commit()
    except IntegrityError:
        await db.rollback()
        logger.info("Find payment by key in exception")
        existing = await _find_payment_by_key(db, booking_id, idem_key)
        if existing is not None:
            logger.info("Return existing payment in exception")
            return _payment_response(existing, None)
        raise

    try:
        logger.info("Begin to initiate Xendit transaction")
        remaining_seconds = _calculate_transaction_expires(db_now, booking.expires_at)
        provider_request = await xendit.create_payment_link(
            external_id=str(payment.id),
            amount=payment.amount,
            description=f"Ticket booking {booking.id}",
            invoice_duration=float(remaining_seconds),
            item_id=str(booking.id),
            item_name=f"Booking: Tier {booking.tier_id}",
            item_quantity=booking.qty,
        )
        logger.info("Set Payment data with provider data")
        payment.checkout_url = provider_request.invoice_url
        payment.provider_ref = _validate_provider_request(payment, provider_request)
        await _apply_provider_status(booking, payment, str(provider_request.status))
        await db.commit()
    except (ConflictError, PaymentProviderError):
        logger.info("Rollback Payment transaction due to exception")
        await db.rollback()
        raise

    await db.refresh(payment)
    logger.info("Return Payment in final")
    return _payment_response(payment, provider_request)


async def handle_payment_webhook(
    db: AsyncSession, payload: XenditInvoiceCallback
) -> None:
    logger.info("Start post-payment webhook process")
    payment = await db.scalar(
        select(Payment).where(Payment.provider_ref == payload.id).with_for_update()
    )
    if payment is None:
        try:
            payment_id = UUID(payload.external_id)
        except ValueError:
            raise NotFoundError("Payment not found") from None

        payment = await db.scalar(
            select(Payment).where(Payment.id == payment_id).with_for_update()
        )
        if payment is None:
            raise NotFoundError("Payment not found")
        if payment.provider_ref and payment.provider_ref != payload.id:
            raise ConflictError("Xendit invoice reference does not match")
        payment.provider_ref = payload.id

    try:
        external_payment_id = UUID(payload.external_id)
    except ValueError:
        external_payment_id = None
    if external_payment_id is not None and external_payment_id != payment.id:
        raise ConflictError("Xendit external ID does not match this payment")

    booking = await db.scalar(
        select(Booking).where(Booking.id == payment.booking_id).with_for_update()
    )
    if booking is None:
        raise NotFoundError("Payment not found")
    if payment.provider_ref != payload.id:
        raise ConflictError("Xendit invoice reference does not match")
    if Decimal(str(payload.amount)) != Decimal(payment.amount):
        raise ConflictError("Xendit payment amount does not match")

    payment.callback_data = payload.callback_payload()
    payment.callback_received_at = func.now()

    logger.info("Applying Xendit invoice callback status")
    await _apply_provider_status(booking, payment, payload.status)

    logger.info("Callback processed successfully")
    await db.commit()
