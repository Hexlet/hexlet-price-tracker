import hashlib
import json
import logging
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from typing import Any, cast
from uuid import uuid4

from django.db import DatabaseError, IntegrityError, transaction
from django.utils import timezone

from apps.billing.dto.checkout_dto import (
    CheckoutCommand,
    CheckoutRequestDTO,
)
from apps.billing.dto.payment_dto import PaymentResponseDTO
from apps.billing.models import (
    CheckoutIdempotency,
    Payment,
    Plan,
    Subscription,
)
from apps.billing.services.payment_gateway import (
    DeclineReason,
    PaymentGateway,
    PaymentGatewayError,
    PaymentRequest,
    get_payment_gateway,
)
from apps.billing.services.subscription_service import (
    get_subscription,
    serialize_subscription,
)
from apps.users.models import User

logger = logging.getLogger(__name__)

PERIOD_DURATIONS = {
    Subscription.BillingPeriod.MONTHLY: timedelta(days=30),
    Subscription.BillingPeriod.ANNUAL: timedelta(days=365),
}
PROCESSING_STALE_AFTER = timedelta(minutes=10)

DEFAULT_DECLINE_MESSAGE = "Платёж отклонён."
DECLINE_MESSAGES = {
    DeclineReason.CARD_DECLINED: "Карта отклонена банком.",
    DeclineReason.INSUFFICIENT_FUNDS: "Недостаточно средств на карте.",
    DeclineReason.EXPIRED_CARD: "Срок действия карты истёк.",
    DeclineReason.UNKNOWN: DEFAULT_DECLINE_MESSAGE,
}
PUBLIC_DECLINE_MESSAGES = frozenset(DECLINE_MESSAGES.values())


class InvalidPlanError(Exception):
    """Выбранный тариф нельзя оплатить."""

    def __init__(self, public_message: str) -> None:
        self.public_message = public_message
        super().__init__(public_message)


class PaymentDeclinedError(Exception):
    """Платёжный шлюз отклонил оплату."""

    def __init__(
        self,
        public_message: str = DEFAULT_DECLINE_MESSAGE,
    ) -> None:
        self.public_message = public_message
        super().__init__(public_message)


class IdempotencyConflictError(Exception):
    """Ключ идемпотентности уже использован с другим запросом."""


class IdempotencyInProgressError(Exception):
    """Запрос с этим ключом идемпотентности ещё обрабатывается."""


@dataclass(frozen=True)
class CheckoutResult:
    subscription: Subscription | None
    payment: Payment | None
    response: dict[str, Any]


def _resolve_plan(plan_code: str) -> Plan:
    plan = Plan.objects.filter(code__iexact=plan_code.strip()).first()
    if plan is None:
        raise InvalidPlanError("Неизвестный тариф.")
    if plan.code == Plan.Code.FREE:
        raise InvalidPlanError("Тариф Free не требует оплаты.")
    return plan


def _period_price(plan: Plan, billing_period: str) -> Decimal:
    if billing_period == Subscription.BillingPeriod.ANNUAL:
        return plan.annual_price
    return plan.monthly_price


def _request_hash(
    plan: Plan,
    billing_period: str,
    payload: CheckoutRequestDTO,
) -> str:
    canonical = {
        "plan_code": plan.code,
        "billing_period": billing_period,
        "card_last4": payload.card.number[-4:],
        "email": payload.email,
    }
    encoded = json.dumps(
        canonical,
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    return hashlib.sha256(encoded).hexdigest()


ACTIVE_IDEMPOTENCY_STATUSES = (
    CheckoutIdempotency.Status.PROCESSING,
    CheckoutIdempotency.Status.CHARGED,
)


def _claim_idempotency_key(
    user: User,
    key: str,
    request_hash: str,
) -> tuple[CheckoutIdempotency, bool]:
    try:
        with transaction.atomic():
            record = CheckoutIdempotency.objects.create(
                user=user,
                key=key,
                request_hash=request_hash,
            )
        return record, True
    except IntegrityError:
        existing = CheckoutIdempotency.objects.filter(
            user=user,
            key=key,
        ).first()
        if existing is not None:
            return existing, False
        active_record_exists = CheckoutIdempotency.objects.filter(
            user=user,
            status__in=ACTIVE_IDEMPOTENCY_STATUSES,
        ).exists()
        if active_record_exists:
            raise IdempotencyInProgressError(
                "Другой запрос на оплату уже обрабатывается."
            )
        raise


def _is_processing_stale(record: CheckoutIdempotency) -> bool:
    return (
        record.status == CheckoutIdempotency.Status.PROCESSING
        and timezone.now() - record.updated_at >= PROCESSING_STALE_AFTER
    )


def _claim_stale_processing(record: CheckoutIdempotency) -> None:
    now = timezone.now()
    updated = CheckoutIdempotency.objects.filter(
        pk=record.pk,
        status=CheckoutIdempotency.Status.PROCESSING,
        updated_at=record.updated_at,
    ).update(updated_at=now)
    if updated != 1:
        raise IdempotencyInProgressError(
            "Запрос с этим ключом идемпотентности ещё обрабатывается."
        )
    record.updated_at = now


def _store_failure(
    record: CheckoutIdempotency,
    response_status: int,
    message: str,
) -> None:
    record.status = CheckoutIdempotency.Status.FAILED
    record.response_status = response_status
    record.error_message = message
    record.save(
        update_fields=(
            "status",
            "response_status",
            "error_message",
            "updated_at",
        )
    )


def _mark_charge_pending(
    record: CheckoutIdempotency,
    provider: str,
    transaction_id: str,
    message: str,
) -> None:
    record.status = CheckoutIdempotency.Status.CHARGED
    record.provider = provider
    record.provider_transaction_id = transaction_id
    record.response_status = 503
    record.error_message = message
    try:
        record.save(
            update_fields=(
                "status",
                "provider",
                "provider_transaction_id",
                "response_status",
                "error_message",
                "updated_at",
            )
        )
    except DatabaseError as error:
        logger.error(
            "Не удалось зафиксировать результат списания: "
            "provider=%s error_type=%s",
            provider,
            type(error).__name__,
        )


def _public_decline_message(message: str | None) -> str:
    """Не даёт вернуть клиенту сохранённый сырой текст провайдера."""
    if message is not None and message in PUBLIC_DECLINE_MESSAGES:
        return message
    return DEFAULT_DECLINE_MESSAGE


def _replay_checkout(
    record: CheckoutIdempotency,
    request_hash: str,
) -> CheckoutResult:
    if record.request_hash != request_hash:
        raise IdempotencyConflictError(
            "Ключ идемпотентности уже использован с другим запросом."
        )

    if record.status == CheckoutIdempotency.Status.PROCESSING:
        raise IdempotencyInProgressError(
            "Запрос с этим ключом идемпотентности ещё обрабатывается."
        )

    if record.status == CheckoutIdempotency.Status.CHARGED:
        raise IdempotencyConflictError(
            "Некорректное состояние ключа идемпотентности."
        )

    if record.status == CheckoutIdempotency.Status.FAILED:
        if record.response_status == 402:
            raise PaymentDeclinedError(
                _public_decline_message(record.error_message)
            )
        raise PaymentGatewayError(
            record.error_message or "Платёжный шлюз недоступен."
        )

    payment = record.payment
    if payment is None or not isinstance(record.response, dict):
        raise IdempotencyConflictError(
            "Некорректное состояние ключа идемпотентности."
        )

    return CheckoutResult(
        subscription=payment.subscription,
        payment=payment,
        response=cast(dict[str, Any], record.response),
    )


def _persist_successful_checkout(
    *,
    user: User,
    payload: CheckoutRequestDTO,
    plan: Plan,
    billing_period: Subscription.BillingPeriod,
    amount: Decimal,
    record: CheckoutIdempotency,
    provider: str,
    transaction_id: str,
) -> CheckoutResult:
    with transaction.atomic():
        base_subscription = get_subscription(user)
        subscription = (
            Subscription.objects.select_for_update()
            .select_related("plan")
            .get(pk=base_subscription.pk)
        )
        now = timezone.now()
        subscription.plan = plan
        subscription.status = Subscription.Status.ACTIVE
        subscription.billing_period = billing_period
        subscription.started_at = now
        subscription.current_period_end = now + PERIOD_DURATIONS[billing_period]
        subscription.is_auto_renew = True
        subscription.save()

        payment = Payment.objects.create(
            user=user,
            subscription=subscription,
            plan=plan,
            billing_period=billing_period,
            amount=amount,
            currency=plan.currency,
            status=Payment.Status.SUCCEEDED,
            provider=provider,
            transaction_id=transaction_id,
            card_last4=payload.card.number[-4:],
            email=payload.email,
            paid_at=now,
        )

        response = {
            "subscription": serialize_subscription(subscription),
            "payment": serialize_payment(payment),
            "message": f"Тариф {subscription.plan.name} активирован",
        }

        record.status = CheckoutIdempotency.Status.SUCCEEDED
        record.payment = payment
        record.response = response
        record.response_status = 200
        record.error_message = ""
        record.provider = provider
        record.provider_transaction_id = transaction_id
        record.save(
            update_fields=(
                "status",
                "payment",
                "response",
                "response_status",
                "error_message",
                "provider",
                "provider_transaction_id",
                "updated_at",
            )
        )

    return CheckoutResult(
        subscription=subscription,
        payment=payment,
        response=response,
    )


def _finalize_charge(
    *,
    user: User,
    payload: CheckoutRequestDTO,
    plan: Plan,
    billing_period: Subscription.BillingPeriod,
    amount: Decimal,
    record: CheckoutIdempotency,
    provider: str,
    transaction_id: str,
) -> CheckoutResult:
    try:
        return _persist_successful_checkout(
            user=user,
            payload=payload,
            plan=plan,
            billing_period=billing_period,
            amount=amount,
            record=record,
            provider=provider,
            transaction_id=transaction_id,
        )
    except DatabaseError as error:
        logger.error(
            "Не удалось сохранить результат оплаты: provider=%s error_type=%s",
            provider,
            type(error).__name__,
        )
        message = "Не удалось сохранить результат оплаты."
        _mark_charge_pending(
            record,
            provider,
            transaction_id,
            message,
        )
        raise PaymentGatewayError(message) from error


def checkout(
    user: User,
    command: CheckoutCommand,
    gateway: PaymentGateway | None = None,
) -> CheckoutResult:
    """Проводит оплату и активирует подписку пользователя."""
    payload = command.payload
    idempotency_key = command.idempotency_key or f"auto-{uuid4().hex}"
    plan = _resolve_plan(payload.plan_code)
    billing_period = Subscription.BillingPeriod(payload.billing_period)
    amount = _period_price(plan, billing_period)
    request_hash = _request_hash(plan, billing_period, payload)

    record, created = _claim_idempotency_key(
        user,
        idempotency_key,
        request_hash,
    )
    if not created:
        if record.request_hash != request_hash:
            raise IdempotencyConflictError(
                "Ключ идемпотентности уже использован с другим запросом."
            )
        if record.status == CheckoutIdempotency.Status.PROCESSING:
            if not _is_processing_stale(record):
                raise IdempotencyInProgressError(
                    "Запрос с этим ключом идемпотентности ещё обрабатывается."
                )
            _claim_stale_processing(record)
        elif record.status == CheckoutIdempotency.Status.CHARGED:
            if not record.provider or not record.provider_transaction_id:
                raise IdempotencyConflictError(
                    "Некорректное состояние ключа идемпотентности."
                )
            return _finalize_charge(
                user=user,
                payload=payload,
                plan=plan,
                billing_period=billing_period,
                amount=amount,
                record=record,
                provider=record.provider,
                transaction_id=record.provider_transaction_id,
            )
        else:
            return _replay_checkout(record, request_hash)

    try:
        gateway = gateway or get_payment_gateway()
        result = gateway.charge(
            PaymentRequest(
                amount=amount,
                currency=plan.currency,
                card_number=payload.card.number,
                card_expiry=payload.card.expiry,
                card_cvc=payload.card.cvc,
                email=payload.email,
                idempotency_key=f"checkout:{user.pk}:{record.key}",
            )
        )
    except Exception as error:
        logger.error(
            "Ошибка платёжного шлюза при списании: provider=%s error_type=%s",
            getattr(gateway, "provider", "unknown"),
            type(error).__name__,
        )
        message = "Платёжный шлюз недоступен."
        _store_failure(record, 503, message)
        raise PaymentGatewayError(message) from error

    if not result.succeeded:
        reason = result.decline_reason or DeclineReason.UNKNOWN
        message = DECLINE_MESSAGES[reason]
        logger.warning(
            "Платёж отклонён: provider=%s reason=%s",
            gateway.provider,
            reason.value,
        )
        _store_failure(record, 402, message)
        raise PaymentDeclinedError(message)

    return _finalize_charge(
        user=user,
        payload=payload,
        plan=plan,
        billing_period=billing_period,
        amount=amount,
        record=record,
        provider=gateway.provider,
        transaction_id=result.transaction_id,
    )


def serialize_payment(payment: Payment) -> dict[str, Any]:
    """Сериализует платёж в frontend-контракт.

    Полный номер карты и CVC в ответ не попадают.
    """
    dto = PaymentResponseDTO(
        id=payment.pk,
        status=payment.status,
        amount=payment.amount,
        currency=payment.currency,
        provider=payment.provider,
        transaction_id=payment.transaction_id,
        card_last4=payment.card_last4,
        email=payment.email,
        billing_period=payment.billing_period,
        created_at=payment.created_at,
        paid_at=payment.paid_at,
    )
    return dto.model_dump(mode="json")
