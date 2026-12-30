from datetime import timedelta
from typing import Any
from unittest.mock import Mock, patch

from django.contrib import admin
from django.db import DatabaseError
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.billing.admin import PaymentAdmin
from apps.billing.dto.checkout_dto import (
    CheckoutCommand,
    CheckoutRequestDTO,
)
from apps.billing.models import (
    CheckoutIdempotency,
    Payment,
    Plan,
    Subscription,
)
from apps.billing.services.checkout_service import (
    _request_hash,
    checkout,
)
from apps.billing.services.payment_gateway import (
    DeclineReason,
    PaymentGateway,
    PaymentResult,
)
from apps.users.models import User

CHECKOUT_URL = reverse("billing:checkout")
VALID_CARD = "4111111111111111"


class CheckoutViewTest(TestCase):
    def setUp(self) -> None:
        self.user = User.objects.create_user(
            username="buyer",
            email="buyer@example.com",
            password="StrongPass12345!",
            role="user",
        )
        self.client.force_login(self.user)
        self.pro_plan = Plan.objects.get(code=Plan.Code.PRO)
        self.agency_plan = Plan.objects.get(code=Plan.Code.AGENCY)
        self.free_plan = Plan.objects.get(code=Plan.Code.FREE)

    def payload(self, **overrides: Any) -> dict[str, Any]:
        data: dict[str, Any] = {
            "plan_code": "Pro",
            "billing_period": "monthly",
            "card": {
                "number": VALID_CARD,
                "expiry": "12/30",
                "cvc": "123",
            },
            "email": "buyer@example.com",
        }
        data.update(overrides)
        return data

    def post_json(
        self,
        payload: dict[str, Any],
        *,
        client: Client | None = None,
        idempotency_key: str | None = None,
    ) -> Any:
        headers: dict[str, str] = {}
        if idempotency_key is not None:
            headers["HTTP_IDEMPOTENCY_KEY"] = idempotency_key
        return (client or self.client).post(
            CHECKOUT_URL,
            data=payload,
            content_type="application/json",
            **headers,
        )

    def test_monthly_checkout_activates_subscription_and_records_payment(
        self,
    ) -> None:
        response = self.post_json(self.payload())

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["subscription"]["plan"], Plan.Code.PRO)
        self.assertEqual(data["subscription"]["period"], "monthly")
        self.assertEqual(data["message"], "Тариф Pro активирован")

        subscription = Subscription.objects.get(user=self.user)
        self.assertEqual(subscription.plan, self.pro_plan)
        self.assertEqual(subscription.status, Subscription.Status.ACTIVE)
        self.assertEqual(
            subscription.billing_period,
            Subscription.BillingPeriod.MONTHLY,
        )
        self.assertTrue(subscription.is_auto_renew)
        self.assertIsNotNone(subscription.current_period_end)
        assert subscription.current_period_end is not None
        self.assertAlmostEqual(
            subscription.current_period_end - timezone.now(),
            timedelta(days=30),
            delta=timedelta(minutes=1),
        )

        payment = Payment.objects.get(user=self.user)
        self.assertEqual(payment.status, Payment.Status.SUCCEEDED)
        self.assertEqual(payment.provider, "mock")
        self.assertEqual(payment.amount, self.pro_plan.monthly_price)
        self.assertEqual(payment.currency, "RUB")
        self.assertEqual(payment.billing_period, "monthly")
        self.assertEqual(payment.card_last4, "1111")
        self.assertEqual(payment.email, "buyer@example.com")
        self.assertTrue(payment.transaction_id.startswith("mock-"))
        self.assertIsNotNone(payment.paid_at)
        self.assertEqual(data["payment"]["id"], payment.pk)
        self.assertEqual(data["payment"]["card_last4"], "1111")

    def test_annual_checkout_uses_annual_price_and_period(self) -> None:
        response = self.post_json(
            self.payload(
                plan_code="Agency",
                billing_period="annual",
            )
        )

        self.assertEqual(response.status_code, 200)
        subscription = Subscription.objects.get(user=self.user)
        self.assertEqual(subscription.plan, self.agency_plan)
        self.assertEqual(
            subscription.billing_period,
            Subscription.BillingPeriod.ANNUAL,
        )
        assert subscription.current_period_end is not None
        self.assertAlmostEqual(
            subscription.current_period_end - timezone.now(),
            timedelta(days=365),
            delta=timedelta(minutes=1),
        )

        payment = Payment.objects.get(user=self.user)
        self.assertEqual(payment.amount, self.agency_plan.annual_price)
        self.assertEqual(payment.billing_period, "annual")

    def test_yearly_alias_is_normalized_to_annual(self) -> None:
        response = self.post_json(self.payload(billing_period="yearly"))

        self.assertEqual(response.status_code, 200)
        subscription = Subscription.objects.get(user=self.user)
        self.assertEqual(
            subscription.billing_period,
            Subscription.BillingPeriod.ANNUAL,
        )

    def test_unknown_plan_returns_field_error(self) -> None:
        response = self.post_json(self.payload(plan_code="Enterprise"))

        self.assertEqual(response.status_code, 400)
        self.assertIn("plan_code", response.json()["errors"])
        self.assertFalse(Payment.objects.exists())
        subscription = Subscription.objects.get(user=self.user)
        self.assertEqual(subscription.plan, self.free_plan)

    def test_free_plan_is_rejected(self) -> None:
        response = self.post_json(self.payload(plan_code="Free"))

        self.assertEqual(response.status_code, 400)
        self.assertIn("plan_code", response.json()["errors"])
        self.assertFalse(Payment.objects.exists())

    def test_invalid_billing_period_returns_field_error(self) -> None:
        response = self.post_json(self.payload(billing_period="weekly"))

        self.assertEqual(response.status_code, 400)
        self.assertIn("billing_period", response.json()["errors"])
        self.assertFalse(Payment.objects.exists())

    def test_unsupported_media_type_returns_415(self) -> None:
        response = self.client.post(
            CHECKOUT_URL,
            data="{}",
            content_type="text/plain",
        )

        self.assertEqual(response.status_code, 415)
        self.assertEqual(
            response.json(),
            {"error": "unsupported_media_type"},
        )

    def test_invalid_json_returns_400(self) -> None:
        response = self.client.post(
            CHECKOUT_URL,
            data="{",
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json(), {"error": "invalid_json"})

    def test_non_object_json_returns_400(self) -> None:
        response = self.client.post(
            CHECKOUT_URL,
            data="[]",
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json(), {"error": "invalid_json"})

    def test_invalid_card_number_returns_field_error(self) -> None:
        response = self.post_json(
            self.payload(
                card={"number": "1234", "expiry": "12/30", "cvc": "123"}
            )
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("card.number", response.json()["errors"])
        self.assertFalse(Payment.objects.exists())

    def test_expired_card_returns_field_error(self) -> None:
        response = self.post_json(
            self.payload(
                card={
                    "number": VALID_CARD,
                    "expiry": "01/20",
                    "cvc": "123",
                }
            )
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("card.expiry", response.json()["errors"])

    def test_invalid_cvc_returns_field_error(self) -> None:
        response = self.post_json(
            self.payload(
                card={
                    "number": VALID_CARD,
                    "expiry": "12/30",
                    "cvc": "1",
                }
            )
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("card.cvc", response.json()["errors"])

    def test_invalid_email_returns_field_error(self) -> None:
        response = self.post_json(self.payload(email="not-an-email"))

        self.assertEqual(response.status_code, 400)
        self.assertIn("email", response.json()["errors"])

    def test_too_long_email_returns_field_error(self) -> None:
        email = f"{'a' * 245}@example.com"
        self.assertGreater(len(email), 254)

        response = self.post_json(self.payload(email=email))

        self.assertEqual(response.status_code, 400)
        self.assertIn("email", response.json()["errors"])
        self.assertFalse(Payment.objects.exists())

    def test_invalid_utf8_body_returns_400(self) -> None:
        response = self.client.post(
            CHECKOUT_URL,
            data=b"\xff\xfe",
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json(), {"error": "invalid_json"})

    def test_declined_payment_does_not_activate_subscription(self) -> None:
        response = self.post_json(
            self.payload(
                card={
                    "number": "4000000000000002",
                    "expiry": "12/30",
                    "cvc": "123",
                }
            )
        )

        self.assertEqual(response.status_code, 402)
        self.assertEqual(
            response.json()["errors"]["card"],
            ["Карта отклонена банком."],
        )
        self.assertFalse(Payment.objects.exists())
        subscription = Subscription.objects.get(user=self.user)
        self.assertEqual(subscription.plan, self.free_plan)
        self.assertIsNone(subscription.current_period_end)

    def test_payment_survives_subscription_deletion(self) -> None:
        self.post_json(self.payload())
        payment = Payment.objects.get(user=self.user)

        Subscription.objects.filter(user=self.user).delete()

        payment.refresh_from_db()
        self.assertIsNone(payment.subscription)
        self.assertEqual(payment.amount, self.pro_plan.monthly_price)

    @override_settings(
        BILLING_PAYMENT_GATEWAY=(
            "apps.billing.services.payment_gateway.MissingGateway"
        )
    )
    def test_misconfigured_gateway_returns_503(self) -> None:
        response = self.post_json(self.payload())

        self.assertEqual(response.status_code, 503)
        self.assertEqual(
            response.json()["error"], "payment_gateway_unavailable"
        )
        self.assertFalse(Payment.objects.exists())
        subscription = Subscription.objects.get(user=self.user)
        self.assertEqual(subscription.plan, self.free_plan)

    def test_gateway_charge_failure_returns_503(self) -> None:
        gateway = Mock(spec=PaymentGateway)
        gateway.charge.side_effect = RuntimeError("provider timeout")

        with patch(
            "apps.billing.services.checkout_service.get_payment_gateway",
            return_value=gateway,
        ):
            response = self.post_json(self.payload())

        self.assertEqual(response.status_code, 503)
        self.assertEqual(
            response.json()["error"], "payment_gateway_unavailable"
        )
        self.assertFalse(Payment.objects.exists())
        subscription = Subscription.objects.get(user=self.user)
        self.assertEqual(subscription.plan, self.free_plan)

    def test_anonymous_user_is_redirected_to_login(self) -> None:
        anonymous = Client()

        response = self.post_json(self.payload(), client=anonymous)

        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("users:login"), response["Location"])

    def test_payment_admin_forbids_mutations(self) -> None:
        model_admin = PaymentAdmin(Payment, admin.site)
        request = Mock()

        self.assertFalse(model_admin.has_add_permission(request))
        self.assertFalse(model_admin.has_change_permission(request))
        self.assertFalse(model_admin.has_delete_permission(request))

    def test_request_hash_excludes_card_number_and_cvc(self) -> None:
        first = CheckoutRequestDTO.model_validate(
            self.payload(
                card={
                    "number": "4111111111111111",
                    "expiry": "12/30",
                    "cvc": "123",
                }
            )
        )
        second = CheckoutRequestDTO.model_validate(
            self.payload(
                card={
                    "number": "4111110000091111",
                    "expiry": "12/30",
                    "cvc": "999",
                }
            )
        )

        self.assertEqual(
            _request_hash(self.pro_plan, "monthly", first),
            _request_hash(self.pro_plan, "monthly", second),
        )

    def test_same_idempotency_key_with_different_card_last4_conflicts(
        self,
    ) -> None:
        gateway = self.gateway_mock()

        with patch(
            "apps.billing.services.checkout_service.get_payment_gateway",
            return_value=gateway,
        ):
            first = self.post_json(
                self.payload(),
                idempotency_key="checkout-key-1",
            )
            second = self.post_json(
                self.payload(
                    card={
                        "number": "4000000000000002",
                        "expiry": "12/30",
                        "cvc": "123",
                    }
                ),
                idempotency_key="checkout-key-1",
            )

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 409)
        self.assertEqual(
            second.json()["error"],
            "idempotency_key_conflict",
        )
        self.assertEqual(gateway.charge.call_count, 1)
        self.assertEqual(Payment.objects.count(), 1)

    def test_email_length_boundary(self) -> None:
        domain = f"{'b' * 63}.{'c' * 63}.{'d' * 61}"
        max_email = f"{'a' * 64}@{domain}"
        self.assertEqual(len(max_email), 254)

        accepted = self.post_json(self.payload(email=max_email))
        self.assertEqual(accepted.status_code, 200)

        too_long_domain = f"{'b' * 63}.{'c' * 63}.{'d' * 62}"
        too_long_email = f"{'a' * 64}@{too_long_domain}"
        self.assertEqual(len(too_long_email), 255)
        rejected = self.post_json(self.payload(email=too_long_email))
        self.assertEqual(rejected.status_code, 400)
        self.assertIn("email", rejected.json()["errors"])

    def test_get_method_is_not_allowed(self) -> None:
        response = self.client.get(CHECKOUT_URL)

        self.assertEqual(response.status_code, 405)

    def test_csrf_is_enforced(self) -> None:
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(self.user)
        csrf_client.get(CHECKOUT_URL)
        token = csrf_client.cookies["XSRF-TOKEN"].value

        rejected = self.post_json(self.payload(), client=csrf_client)
        self.assertEqual(rejected.status_code, 403)

        accepted = csrf_client.post(
            CHECKOUT_URL,
            data=self.payload(),
            content_type="application/json",
            HTTP_X_XSRF_TOKEN=token,
        )
        self.assertEqual(accepted.status_code, 200)
        self.assertTrue(Payment.objects.exists())

    def gateway_mock(self, *, transaction_id: str = "txn-once") -> Mock:
        gateway = Mock(spec=PaymentGateway)
        gateway.provider = "mock"
        gateway.charge.return_value = PaymentResult(
            succeeded=True,
            transaction_id=transaction_id,
        )
        return gateway

    def test_same_idempotency_key_replays_response_without_second_charge(
        self,
    ) -> None:
        gateway = self.gateway_mock()

        with patch(
            "apps.billing.services.checkout_service.get_payment_gateway",
            return_value=gateway,
        ):
            first = self.post_json(
                self.payload(),
                idempotency_key="checkout-key-1",
            )
            second = self.post_json(
                self.payload(),
                idempotency_key="checkout-key-1",
            )

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(first.json(), second.json())
        self.assertEqual(gateway.charge.call_count, 1)
        self.assertEqual(Payment.objects.count(), 1)
        self.assertEqual(CheckoutIdempotency.objects.count(), 1)

    def test_different_idempotency_keys_create_distinct_payments(self) -> None:
        gateway = self.gateway_mock()
        gateway.charge.side_effect = (
            PaymentResult(succeeded=True, transaction_id="txn-1"),
            PaymentResult(succeeded=True, transaction_id="txn-2"),
        )

        with patch(
            "apps.billing.services.checkout_service.get_payment_gateway",
            return_value=gateway,
        ):
            first = self.post_json(
                self.payload(),
                idempotency_key="checkout-key-1",
            )
            second = self.post_json(
                self.payload(),
                idempotency_key="checkout-key-2",
            )

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(gateway.charge.call_count, 2)
        self.assertEqual(Payment.objects.count(), 2)

    def test_same_idempotency_key_with_different_payload_returns_conflict(
        self,
    ) -> None:
        gateway = self.gateway_mock()

        with patch(
            "apps.billing.services.checkout_service.get_payment_gateway",
            return_value=gateway,
        ):
            first = self.post_json(
                self.payload(),
                idempotency_key="checkout-key-1",
            )
            second = self.post_json(
                self.payload(email="other@example.com"),
                idempotency_key="checkout-key-1",
            )

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 409)
        self.assertEqual(
            second.json()["error"],
            "idempotency_key_conflict",
        )
        self.assertEqual(gateway.charge.call_count, 1)
        self.assertEqual(Payment.objects.count(), 1)

    def test_declined_payment_replays_same_error_without_second_charge(
        self,
    ) -> None:
        gateway = self.gateway_mock()
        gateway.charge.return_value = PaymentResult(
            succeeded=False,
            transaction_id="",
            decline_reason=DeclineReason.CARD_DECLINED,
        )

        with patch(
            "apps.billing.services.checkout_service.get_payment_gateway",
            return_value=gateway,
        ):
            first = self.post_json(
                self.payload(),
                idempotency_key="checkout-key-1",
            )
            second = self.post_json(
                self.payload(),
                idempotency_key="checkout-key-1",
            )

        self.assertEqual(first.status_code, 402)
        self.assertEqual(second.status_code, 402)
        self.assertEqual(first.json(), second.json())
        self.assertEqual(gateway.charge.call_count, 1)
        self.assertFalse(Payment.objects.exists())

    def test_processing_idempotency_key_returns_409(self) -> None:
        gateway = self.gateway_mock()

        with patch(
            "apps.billing.services.checkout_service.get_payment_gateway",
            return_value=gateway,
        ):
            first = self.post_json(
                self.payload(),
                idempotency_key="checkout-key-1",
            )
            CheckoutIdempotency.objects.filter(key="checkout-key-1").update(
                status=CheckoutIdempotency.Status.PROCESSING
            )
            second = self.post_json(
                self.payload(),
                idempotency_key="checkout-key-1",
            )

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 409)
        self.assertEqual(second.json()["error"], "idempotency_in_progress")
        self.assertEqual(gateway.charge.call_count, 1)

    def test_persistence_failure_remembers_charge_and_replay_finalizes(
        self,
    ) -> None:
        gateway = self.gateway_mock()

        with patch(
            "apps.billing.services.checkout_service.get_payment_gateway",
            return_value=gateway,
        ):
            with patch(
                "apps.billing.services.checkout_service.Payment.objects.create",
                side_effect=DatabaseError("db failure"),
            ):
                first = self.post_json(
                    self.payload(),
                    idempotency_key="checkout-key-1",
                )
            record = CheckoutIdempotency.objects.get(key="checkout-key-1")
            self.assertEqual(
                record.status,
                CheckoutIdempotency.Status.CHARGED,
            )
            self.assertEqual(record.provider, "mock")
            self.assertEqual(
                record.provider_transaction_id,
                "txn-once",
            )
            self.assertFalse(Payment.objects.exists())

            second = self.post_json(
                self.payload(),
                idempotency_key="checkout-key-1",
            )

        self.assertEqual(first.status_code, 503)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(gateway.charge.call_count, 1)
        record.refresh_from_db()
        self.assertEqual(
            record.status,
            CheckoutIdempotency.Status.SUCCEEDED,
        )
        self.assertEqual(Payment.objects.count(), 1)
        subscription = Subscription.objects.get(user=self.user)
        self.assertEqual(subscription.plan, self.pro_plan)

    def test_processing_key_blocks_checkout_with_other_key(self) -> None:
        payload = CheckoutRequestDTO.model_validate(self.payload())
        CheckoutIdempotency.objects.create(
            user=self.user,
            key="checkout-key-1",
            request_hash=_request_hash(
                self.pro_plan,
                "monthly",
                payload,
            ),
        )
        gateway = self.gateway_mock()

        with patch(
            "apps.billing.services.checkout_service.get_payment_gateway",
            return_value=gateway,
        ):
            response = self.post_json(
                self.payload(),
                idempotency_key="checkout-key-2",
            )

        self.assertEqual(response.status_code, 409)
        self.assertEqual(
            response.json()["error"],
            "idempotency_in_progress",
        )
        self.assertEqual(gateway.charge.call_count, 0)
        self.assertFalse(Payment.objects.exists())

    def test_processing_key_blocks_checkout_without_key(self) -> None:
        payload = CheckoutRequestDTO.model_validate(self.payload())
        CheckoutIdempotency.objects.create(
            user=self.user,
            key="checkout-key-1",
            request_hash=_request_hash(
                self.pro_plan,
                "monthly",
                payload,
            ),
        )
        gateway = self.gateway_mock()

        with patch(
            "apps.billing.services.checkout_service.get_payment_gateway",
            return_value=gateway,
        ):
            response = self.post_json(self.payload())

        self.assertEqual(response.status_code, 409)
        self.assertEqual(
            response.json()["error"],
            "idempotency_in_progress",
        )
        self.assertEqual(gateway.charge.call_count, 0)
        self.assertFalse(Payment.objects.exists())

    def test_stale_processing_key_retries_with_same_provider_key(
        self,
    ) -> None:
        payload = CheckoutRequestDTO.model_validate(self.payload())
        record = CheckoutIdempotency.objects.create(
            user=self.user,
            key="checkout-key-1",
            request_hash=_request_hash(
                self.pro_plan,
                "monthly",
                payload,
            ),
        )
        stale_time = timezone.now() - timedelta(minutes=11)
        CheckoutIdempotency.objects.filter(pk=record.pk).update(
            updated_at=stale_time
        )
        gateway = self.gateway_mock()

        with patch(
            "apps.billing.services.checkout_service.get_payment_gateway",
            return_value=gateway,
        ):
            response = self.post_json(
                self.payload(),
                idempotency_key="checkout-key-1",
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(gateway.charge.call_count, 1)
        self.assertEqual(
            gateway.charge.call_args.args[0].idempotency_key,
            f"checkout:{self.user.pk}:checkout-key-1",
        )
        record.refresh_from_db()
        self.assertEqual(
            record.status,
            CheckoutIdempotency.Status.SUCCEEDED,
        )
        self.assertTrue(Payment.objects.exists())

    def test_programming_error_in_persistence_is_not_masked(self) -> None:
        gateway = self.gateway_mock()
        command = CheckoutCommand(
            payload=CheckoutRequestDTO.model_validate(self.payload()),
            idempotency_key="checkout-key-1",
        )

        with patch(
            "apps.billing.services.checkout_service.serialize_payment",
            side_effect=TypeError("serialization bug"),
        ):
            with self.assertRaises(TypeError):
                checkout(self.user, command, gateway=gateway)

        self.assertFalse(Payment.objects.exists())
        self.assertEqual(gateway.charge.call_count, 1)

    def test_gateway_error_log_does_not_expose_payment_data(self) -> None:
        gateway = self.gateway_mock()
        gateway.charge.side_effect = RuntimeError(
            f"declined {VALID_CARD} cvc=123"
        )

        with (
            patch(
                "apps.billing.services.checkout_service.get_payment_gateway",
                return_value=gateway,
            ),
            self.assertLogs(
                "apps.billing.services.checkout_service", level="ERROR"
            ) as captured,
        ):
            self.post_json(self.payload())

        log_text = "\n".join(captured.output)
        self.assertNotIn(VALID_CARD, log_text)
        self.assertNotIn("cvc=123", log_text)

    def test_invalid_idempotency_key_returns_400(self) -> None:
        response = self.post_json(
            self.payload(),
            idempotency_key=" ",
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("Idempotency-Key", response.json()["errors"])
        self.assertFalse(Payment.objects.exists())

    def test_unknown_decline_reason_returns_generic_message(self) -> None:
        gateway = self.gateway_mock()
        gateway.charge.return_value = PaymentResult(
            succeeded=False,
            transaction_id="",
            decline_reason=None,
        )

        with patch(
            "apps.billing.services.checkout_service.get_payment_gateway",
            return_value=gateway,
        ):
            response = self.post_json(self.payload())

        self.assertEqual(response.status_code, 402)
        self.assertEqual(
            response.json()["errors"]["card"],
            ["Платёж отклонён."],
        )

    def test_idempotency_replay_hides_legacy_raw_error(self) -> None:
        gateway = self.gateway_mock()
        gateway.charge.return_value = PaymentResult(
            succeeded=False,
            transaction_id="",
            decline_reason=DeclineReason.CARD_DECLINED,
        )

        with patch(
            "apps.billing.services.checkout_service.get_payment_gateway",
            return_value=gateway,
        ):
            self.post_json(
                self.payload(),
                idempotency_key="checkout-key-1",
            )
            CheckoutIdempotency.objects.filter(key="checkout-key-1").update(
                error_message="provider stack trace with internal details"
            )
            replay = self.post_json(
                self.payload(),
                idempotency_key="checkout-key-1",
            )

        self.assertEqual(replay.status_code, 402)
        self.assertEqual(
            replay.json()["errors"]["card"],
            ["Платёж отклонён."],
        )
        self.assertNotIn("provider stack trace", replay.content.decode())
