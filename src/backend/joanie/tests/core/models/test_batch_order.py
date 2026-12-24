"""Test suite for batch order model."""

import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest import mock

from django.contrib.sites.models import Site
from django.core import mail
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.serializers.json import DjangoJSONEncoder
from django.test import override_settings
from django.utils import timezone as django_timezone

from joanie.core import enums, factories, models
from joanie.core.utils import contract_definition
from joanie.core.utils.batch_order import validate_success_payment
from joanie.core.utils.billing_address import CompanyBillingAddress
from joanie.payment.models import Invoice
from joanie.signature.backends import get_signature_backend
from joanie.tests.base import LoggingTestCase


# pylint: disable=too-many-public-methods, too-many-lines
class BatchOrderModelsTestCase(LoggingTestCase):
    """Test suite for batch order model."""

    @override_settings(
        JOANIE_CATALOG_NAME="Fun-Mooc-Test",
    )
    def test_models_batch_order_init_flow(self):
        """
        When calling init_flow method of batch order the following objects should be
        generated : the contract (agreement) without a context, the quote with its
        context and the state should end in `quoted`. Also, it should send an email
        to the organization owner or admin if it exists that a new quote is created.
        """
        batch_order = factories.BatchOrderFactory(
            state=enums.BATCH_ORDER_STATE_DRAFT,
        )
        organization = batch_order.offering.organizations.first()
        batch_order.organization = organization
        access = factories.UserOrganizationAccessFactory(
            organization=organization, role=enums.OWNER, user__language="en-us"
        )
        batch_order.init_flow()

        batch_order.refresh_from_db()

        self.assertIsNotNone(batch_order.contract)
        self.assertIsNotNone(batch_order.quote.context)
        self.assertEqual(batch_order.state, enums.BATCH_ORDER_STATE_QUOTED)
        # Check email has been sent
        self.assertEqual(len(mail.outbox), 1)

        # Check we send it to the right email
        self.assertEqual(mail.outbox[0].to[0], access.user.email)

        email_content = " ".join(mail.outbox[0].body.split())

        self.assertEqual(
            mail.outbox[0].subject, "A new quote request has arrived in your dashboard!"
        )

        self.assertIn("seats", email_content)
        self.assertIn("A new quote request for the company", email_content)
        self.assertIn(batch_order.company_name, email_content)
        self.assertIn(str(batch_order.nb_seats), email_content)
        self.assertIn(access.user.get_full_name(), email_content)
        self.assertIn(access.user.email, email_content)
        self.assertIn("Fun-Mooc-Test", email_content)

    def test_models_batch_order_freeze_total(self):
        """
        When calling the method `freeze_total` for a batch order, it should set the total amount,
        mark the quote as signed, and create a main invoice. The quote's context should also
        get updated with the new total value.
        """
        batch_order = factories.BatchOrderFactory(
            state=enums.BATCH_ORDER_STATE_ASSIGNED,
        )

        batch_order.freeze_total("1234.56")

        self.assertEqual(batch_order.total, Decimal("1234.56"))
        self.assertIsNotNone(batch_order.quote.organization_signed_on)
        self.assertIsNotNone(batch_order.main_invoice)
        self.assertEqual(
            batch_order.quote.context.get("batch_order").get("total"), "1234.56"
        )

    def test_models_batch_order_freeze_total_state_transition(self):
        """
        The batch order's state should transition from `quoted` to `to_sign` once the
        the method `freeze_total` is called when the payment method is `card_payment` or
        `bank_transfer`. Otherwise, when it's with purchase order, it should stay `quoted`.
        """
        for payment_method, _ in enums.BATCH_ORDER_PAYMENT_METHOD_CHOICES:
            with self.subTest(payment_method=payment_method):
                batch_order = factories.BatchOrderFactory(
                    state=enums.BATCH_ORDER_STATE_ASSIGNED,
                    payment_method=payment_method,
                )

                batch_order.freeze_total("1234.56")

                if payment_method == enums.BATCH_ORDER_WITH_PURCHASE_ORDER:
                    self.assertEqual(batch_order.state, enums.BATCH_ORDER_STATE_QUOTED)
                else:
                    self.assertEqual(batch_order.state, enums.BATCH_ORDER_STATE_TO_SIGN)

    def test_models_batch_order_create_main_invoice(self):
        """
        The batch order's main invoice should only be created once we freeze the total of the
        batch order
        """
        batch_order = factories.BatchOrderFactory(
            state=enums.BATCH_ORDER_STATE_ASSIGNED,
        )

        self.assertIsNone(batch_order.main_invoice)

        batch_order.freeze_total("100.00")

        self.assertTrue(
            Invoice.objects.filter(
                batch_order_id=batch_order.id, parent__isnull=True
            ).exists()
        )

    @override_settings(
        JOANIE_SIGNATURE_BACKEND="joanie.signature.backends.dummy.DummySignatureBackend",
    )
    @mock.patch("joanie.core.utils.issuers.generate_document")
    def test_models_batch_order_submit_for_signature_creates_a_contract(
        self, mock_issuer_generate_document
    ):
        """
        The batch order contract does not contain completed tag submission values
        until it has been submitted for signature. Once submitted, all submission
        values are stored, and an invitation link to sign is returned.

        Since we use the DummyBackendSignature, the buyer is automatically signed
        when the contract is submitted for signature.
        """
        batch_order = factories.BatchOrderFactory(
            nb_seats=2, state=enums.BATCH_ORDER_STATE_QUOTED
        )
        batch_order.freeze_total("100.00")

        self.assertIsNotNone(batch_order.contract)
        self.assertIsNotNone(batch_order.contract.definition)
        self.assertIsNone(batch_order.contract.student_signed_on)
        self.assertIsNone(batch_order.contract.submitted_for_signature_on)
        self.assertIsNone(batch_order.contract.context)
        self.assertIsNone(batch_order.contract.signature_backend_reference)
        self.assertIsNone(batch_order.contract.definition_checksum)

        invitation_link = batch_order.submit_for_signature()

        batch_order.refresh_from_db()
        self.assertIsNotNone(batch_order.contract)
        self.assertIsNotNone(batch_order.contract.student_signed_on)
        self.assertIsNotNone(batch_order.contract.submitted_for_signature_on)
        self.assertIsNotNone(batch_order.contract.context)
        self.assertIsNotNone(batch_order.contract.definition)
        self.assertIsNotNone(batch_order.contract.signature_backend_reference)
        self.assertIsNotNone(batch_order.contract.definition_checksum)

        self.assertIn("https://dummysignaturebackend.fr/?reference=", invitation_link)

        context_with_images = mock_issuer_generate_document.call_args.kwargs["context"]
        organization_logo = context_with_images["organization"]["logo"]
        self.assertIn("data:image/png;base64,", organization_logo)
        self.assertNotIn("logo_id", context_with_images["organization"])

        backend = get_signature_backend()

        backend.confirm_signature(
            reference=batch_order.contract.signature_backend_reference
        )

        batch_order.refresh_from_db()
        # We should see that the organization has signed the contract
        self.assertIsNotNone(batch_order.contract.organization_signed_on)

    def test_models_batch_order_submit_for_signature_a_contract_already_signed_by_buyer(
        self,
    ):
        """
        When submitting a contract that is already signed by the buyer,
        it should raise an error because we cannot submit it again.
        """
        batch_order = factories.BatchOrderFactory(state=enums.BATCH_ORDER_STATE_SIGNING)

        with (
            self.assertRaises(PermissionDenied) as context,
            self.assertLogs("joanie") as logger,
        ):
            batch_order.submit_for_signature()

        self.assertEqual(
            str(context.exception),
            "Contract is already signed by the buyer, cannot resubmit.",
        )
        self.assertLogsEquals(
            logger.records,
            [
                (
                    "ERROR",
                    "Contract is already signed by the buyer, cannot resubmit.",
                    {"contract": dict},
                ),
            ],
        )

    @override_settings(
        JOANIE_SIGNATURE_VALIDITY_PERIOD_IN_SECONDS=60 * 60 * 24 * 15,
        JOANIE_SIGNATURE_BACKEND="joanie.signature.backends.dummy.DummySignatureBackend",
    )
    def test_models_batch_order_submit_for_signature_same_context_but_passed_validity_period(
        self,
    ):
        """
        When the resubmitting a contract and the context has not changed but the validity
        period has passed, it should return an invitation link and update the contract fields :
        'submitted_for_signature_on', 'context', 'definition_checksum',
        and 'signature_backend_reference'.
        """
        batch_order = factories.BatchOrderFactory(state=enums.BATCH_ORDER_STATE_TO_SIGN)
        context = contract_definition.generate_document_context(
            contract_definition=batch_order.offering.product.contract_definition_batch_order,
            user=batch_order.owner,
            batch_order=batch_order,
        )
        contract = batch_order.contract
        contract.context = context
        contract.submitted_for_signature_on = django_timezone.now() - timedelta(days=16)
        contract.save()

        batch_order.refresh_from_db()

        with self.assertLogs("joanie") as logger:
            invitation_url = batch_order.submit_for_signature()

        contract.refresh_from_db()

        self.assertEqual(
            json.loads(DjangoJSONEncoder().encode(context)),
            contract.context,
        )
        self.assertIn("https://dummysignaturebackend.fr/?reference=", invitation_url)
        self.assertIn("fake_dummy_file_hash", contract.definition_checksum)
        self.assertNotEqual("wfl_fake_dummy_id", contract.signature_backend_reference)
        self.assertIsNotNone(contract.submitted_for_signature_on)
        self.assertIsNotNone(contract.student_signed_on)
        self.assertLogsEquals(
            logger.records,
            [
                (
                    "WARNING",
                    "contract is not eligible for signing: signature validity period has passed",
                    {
                        "contract": dict,
                        "submitted_for_signature_on": datetime,
                        "signature_validity_period": int,
                        "valid_until": datetime,
                    },
                ),
                (
                    "INFO",
                    f"Document signature refused for the contract '{contract.id}'",
                ),
                ("INFO", f"Buyer signed the contract '{contract.id}'"),
            ],
        )

    @override_settings(
        JOANIE_SIGNATURE_VALIDITY_PERIOD_IN_SECONDS=60 * 60 * 24 * 15,
        JOANIE_SIGNATURE_BACKEND="joanie.signature.backends.dummy.DummySignatureBackend",
    )
    def test_models_batch_order_submit_for_signature_contract_context_has_changed_and_still_valid(
        self,
    ):
        """
        When the resubmitting a contract because the context has changed and its still in the range
        of validity period, it should return an invitation link and update the contract fields :
        'submitted_for_signature_on', 'context', 'definition_checksum',
        and 'signature_backend_reference'. The newer contract can get sign by the buyer.
        """
        batch_order = factories.BatchOrderFactory(state=enums.BATCH_ORDER_STATE_TO_SIGN)

        batch_order.submit_for_signature()
        # Force change the product title so it modifies the contract's context when compared
        # before submitting a newer version
        batch_order.offering.product.title = "Product 123"
        batch_order.offering.product.save()

        invitation_url = batch_order.submit_for_signature()

        batch_order.contract.refresh_from_db()
        self.assertIn("https://dummysignaturebackend.fr/?reference=", invitation_url)
        # We should get a new signature backend reference
        self.assertNotEqual(
            "wfl_fake_dummy_123", batch_order.contract.signature_backend_reference
        )
        self.assertIn(
            "wfl_fake_dummy_", batch_order.contract.signature_backend_reference
        )
        self.assertIn("fake_dummy_file_hash", batch_order.contract.definition_checksum)
        self.assertIsNotNone(batch_order.contract.submitted_for_signature_on)
        # When using the `DummySignatureBackend`, we mark the contract buyer's signature as signed
        self.assertIsNotNone(batch_order.contract.student_signed_on)

        backend = get_signature_backend()

        backend.confirm_signature(
            reference=batch_order.contract.signature_backend_reference
        )

        batch_order.contract.refresh_from_db()
        # The organization should be marked as signed
        self.assertIsNotNone(batch_order.contract.organization_signed_on)

    @mock.patch(
        "joanie.signature.backends.dummy.DummySignatureBackend.submit_for_signature",
        return_value=("mocked", "mocked"),
    )
    def test_models_batch_order_submit_for_signature(self, _mock_submit_for_signature):
        """
        When submitting the contract for signature for a batch order, it should
        set for the uploaded document title the current date, the related course code
        and the batch order pk.
        """
        batch_order = factories.BatchOrderFactory(
            state=enums.BATCH_ORDER_STATE_ASSIGNED
        )
        batch_order.quote.organization_signed_on = django_timezone.now()
        batch_order.quote.save()

        batch_order.submit_for_signature()
        now = django_timezone.now()

        _mock_submit_for_signature.assert_called_once()
        # Check that the title is correctly formatted
        self.assertEqual(
            _mock_submit_for_signature.call_args[1]["title"],
            f"{now.strftime('%Y-%m-%d')}_{batch_order.offering.course.code}_{batch_order.pk}",
        )
        self.assertEqual(_mock_submit_for_signature.call_args[1]["order"], batch_order)
        self.assertIsInstance(
            _mock_submit_for_signature.call_args[1]["file_bytes"], bytes
        )

    def test_models_batch_order_submit_for_signature_check_contract_context_course_section(
        self,
    ):
        """
        When we call `submit_for_signature`, it will generate the context for the batch order's
        contract of the batch order. We should find the values for the course section where
        the `course_start`, `course_end`, `course_price` and `course_effort` are string type.
        """
        user = factories.UserFactory()
        factories.SiteConfigFactory(
            site=Site.objects.get_current(),
            terms_and_conditions="## Terms ",
        )
        organization = factories.OrganizationFactory()
        factories.OrganizationAddressFactory(organization=organization)
        offering = factories.OfferingFactory(
            organizations=[organization],
            product=factories.ProductFactory(
                quote_definition=factories.QuoteDefinitionFactory(),
                contract_definition_batch_order=factories.ContractDefinitionFactory(
                    language="fr-fr"
                ),
                title="You know nothing Jon Snow",
                target_courses=[
                    factories.CourseFactory(
                        course_runs=[
                            factories.CourseRunFactory(
                                start="2024-02-01T10:00:00+00:00",
                                end="2024-05-31T20:00:00+00:00",
                                enrollment_start="2024-02-01T12:00:00+00:00",
                                enrollment_end="2024-02-01T12:00:00+00:00",
                            )
                        ]
                    )
                ],
            ),
            course=factories.CourseFactory(
                organizations=[organization],
                effort=timedelta(hours=13, minutes=30, seconds=12),
            ),
        )
        batch_order = factories.BatchOrderFactory(
            owner=user,
            offering=offering,
            state=enums.BATCH_ORDER_STATE_QUOTED,
            payment_method=enums.BATCH_ORDER_WITH_PURCHASE_ORDER,
        )
        batch_order.freeze_total("100.00")
        batch_order.quote.tag_has_purchase_order(
            purchase_order_reference="test_reference"
        )

        batch_order.submit_for_signature()

        contract = batch_order.contract
        course_dates = batch_order.get_equivalent_course_run_dates()

        # Course effort check
        self.assertIsInstance(batch_order.offering.course.effort, timedelta)
        self.assertIsInstance(contract.context["course"]["effort"], str)
        self.assertEqual(
            batch_order.offering.course.effort,
            timedelta(hours=13, minutes=30, seconds=12),
        )
        self.assertEqual(contract.context["course"]["effort"], "P0DT13H30M12S")

        # Course start check
        self.assertIsInstance(course_dates["start"], datetime)
        self.assertIsInstance(contract.context["course"]["start"], str)
        self.assertEqual(
            course_dates["start"], datetime(2024, 2, 1, 10, 0, tzinfo=timezone.utc)
        )
        self.assertEqual(contract.context["course"]["start"], "01/02/2024")

        # Course end check
        self.assertIsInstance(course_dates["end"], datetime)
        self.assertIsInstance(contract.context["course"]["end"], str)
        self.assertEqual(
            course_dates["end"], datetime(2024, 5, 31, 20, 0, tzinfo=timezone.utc)
        )
        self.assertEqual(contract.context["course"]["end"], "31/05/2024")

        # Pricing check
        self.assertIsInstance(batch_order.total, Decimal)
        self.assertIsInstance(contract.context["course"]["price"], str)
        self.assertEqual(batch_order.total, Decimal("100.00"))
        self.assertEqual(contract.context["course"]["price"], "100.00")

    def test_models_batch_order_in_state_assigned_without_organization(self):
        """
        A batch order cannot be in state assigned if it's not attached
        to an organization.
        """
        batch_order = factories.BatchOrderFactory(state=enums.BATCH_ORDER_STATE_DRAFT)
        batch_order.organization = None
        batch_order.state = enums.BATCH_ORDER_STATE_ASSIGNED

        with self.assertRaises(ValidationError) as context:
            batch_order.save()

        self.assertTrue(
            "BatchOrder requires organization unless in draft or cancel states."
            in str(context.exception)
        )

    def test_models_batch_order_generate_orders(self):
        """
        Orders for a batch order can be generated when the batch order is in state
        completed only. The orders generated should not have any owners attached to
        it.
        """
        for state, _ in enums.BATCH_ORDER_STATE_CHOICES:
            with self.subTest(state=state):
                batch_order = factories.BatchOrderFactory(
                    state=state,
                    nb_seats=12,
                    payment_method=enums.BATCH_ORDER_WITH_CARD_PAYMENT,
                )
                if state == enums.BATCH_ORDER_STATE_COMPLETED:
                    batch_order.generate_orders()
                    self.assertEqual(batch_order.orders.count(), 12)
                    for order in batch_order.orders.all():
                        self.assertIsNone(order.owner)
                        self.assertEqual(order.state, enums.ORDER_STATE_TO_OWN)
                        self.assertEqual(order.voucher.discount.rate, 1)
                        self.assertEqual(order.nature, enums.ORDER_NATURE_B2B)
                else:
                    with self.assertRaises(ValidationError) as context:
                        batch_order.generate_orders()
                    self.assertTrue(
                        "The batch order is not yet paid." in str(context.exception)
                    )

    def test_models_batch_order_generate_orders_with_quote_missing_purchase_order(self):
        """
        Orders cannot be generated if the batch order's quote has not received the purchase order.
        """
        batch_order = factories.BatchOrderFactory(
            state=enums.BATCH_ORDER_STATE_ASSIGNED,
            payment_method=enums.BATCH_ORDER_WITH_PURCHASE_ORDER,
        )
        batch_order.freeze_total("100.00")

        with self.assertRaises(ValidationError) as context:
            batch_order.generate_orders()
        self.assertTrue("The batch order is not yet paid." in str(context.exception))

    def test_models_batch_order_generate_orders_with_quote_with_purchase_order_payment_method(
        self,
    ):
        """
        When batch order's payment method is with `purchase_order`, once the
        contract is signed by the buyer, it transitions to completed and generates the orders.
        """
        batch_order = factories.BatchOrderFactory(
            state=enums.BATCH_ORDER_STATE_QUOTED,
            nb_seats=5,
            payment_method=enums.BATCH_ORDER_WITH_PURCHASE_ORDER,
        )
        # All the steps allowing the state of batch order to transition to `completed``
        batch_order.freeze_total("100.00")
        batch_order.quote.tag_has_purchase_order(
            purchase_order_reference="test_reference"
        )
        batch_order.submit_for_signature()

        batch_order.refresh_from_db()

        self.assertEqual(batch_order.orders.count(), 5)
        self.assertEqual(batch_order.state, enums.BATCH_ORDER_STATE_COMPLETED)
        for order in batch_order.orders.all():
            self.assertIsNone(order.owner)
            self.assertEqual(order.state, enums.ORDER_STATE_TO_OWN)
            self.assertEqual(order.voucher.discount.rate, 1)

    def test_models_batch_order_generate_orders_with_orders_already_generated(self):
        """
        If we try to generate orders for a batch order that has already generated them,
        it should raise a validation error.
        """
        batch_order = factories.BatchOrderFactory(
            state=enums.BATCH_ORDER_STATE_COMPLETED,
            payment_method=enums.BATCH_ORDER_WITH_BANK_TRANSFER,
        )

        with self.assertRaises(ValidationError) as context:
            batch_order.generate_orders()

        self.assertTrue(
            "The batch order has already generated orders." in str(context.exception)
        )

    def test_models_batch_order_create_billing_address(self):
        """
        When we call the method to create a billing address, it should take
        the informations about the company from the batch order object.
        """
        batch_order = factories.BatchOrderFactory()

        billing_address = batch_order.create_billing_address()

        self.assertEqual(
            billing_address,
            CompanyBillingAddress(
                address=batch_order.billing_address["address"],
                postcode=batch_order.billing_address["postcode"],
                city=batch_order.billing_address["city"],
                country=batch_order.billing_address["country"],
                first_name=batch_order.billing_address["contact_name"],
                language=batch_order.owner.language,
                last_name="",
            ),
        )

    def test_models_batch_order_property_vouchers_when_state_not_completed(self):
        """
        The property vouchers should return an empty list if the state of the batch order
        is not completed with payment methods `card_payment` and `bank_transfer`.
        """
        for payment_method in [
            payment_method
            for payment_method, _ in enums.BATCH_ORDER_PAYMENT_METHOD_CHOICES
            if payment_method != enums.BATCH_ORDER_WITH_PURCHASE_ORDER
        ]:
            for state in [
                state
                for state, _ in enums.BATCH_ORDER_STATE_CHOICES
                if state != enums.BATCH_ORDER_STATE_COMPLETED
            ]:
                with self.subTest(payment_method=payment_method, state=state):
                    if (
                        state == enums.BATCH_ORDER_STATE_FAILED_PAYMENT
                        and payment_method == enums.BATCH_ORDER_WITH_BANK_TRANSFER
                    ):
                        continue
                    batch_order = factories.BatchOrderFactory(
                        state=state, payment_method=payment_method
                    )

                    self.assertListEqual([], batch_order.vouchers)

    def test_models_batch_order_property_vouchers_with_purchase_order_payment_method(
        self,
    ):
        """
        The property `vouchers` should return an empty list when the orders are not generated,
        or if the batch order is cancelled when it uses purchase order payment method.
        """
        for state, _ in enums.BATCH_ORDER_STATE_CHOICES:
            with self.subTest(state=state):
                batch_order = factories.BatchOrderFactory(
                    state=state, payment_method=enums.BATCH_ORDER_WITH_PURCHASE_ORDER
                )
                if batch_order.has_orders_generated:
                    continue
                self.assertListEqual([], batch_order.vouchers)

    def test_models_batch_order_property_vouchers_when_batch_order_was_completed_to_canceled(
        self,
    ):
        """
        The property vouchers should return an empty list when we cancel a completed batch order.
        The voucher is deleted once the batch order is canceled.
        """
        for payment_method, _ in enums.BATCH_ORDER_PAYMENT_METHOD_CHOICES:
            with self.subTest(payment_method=payment_method):
                batch_order = factories.BatchOrderFactory(
                    state=enums.BATCH_ORDER_STATE_COMPLETED,
                    payment_method=payment_method,
                    nb_seats=1,
                )

                if payment_method == enums.BATCH_ORDER_WITH_CARD_PAYMENT:
                    batch_order.generate_orders()

                # Store the vouchers
                voucher_codes = batch_order.vouchers

                batch_order.flow.cancel()
                batch_order.cancel_orders()

                self.assertListEqual([], batch_order.vouchers)
                self.assertIsNone(batch_order.orders.last().voucher)
                self.assertFalse(
                    models.Voucher.objects.filter(code__in=voucher_codes).exists()
                )

    def test_models_batch_order_property_vouchers(self):
        """
        The property vouchers should return the list of vouchers codes that are attached
        to the orders of the batch order.
        """
        for payment_method, _ in enums.BATCH_ORDER_PAYMENT_METHOD_CHOICES:
            with self.subTest(payment=payment_method):
                batch_order = factories.BatchOrderFactory(
                    payment_method=payment_method,
                    state=enums.BATCH_ORDER_STATE_COMPLETED,
                    nb_seats=3,
                )
                if payment_method == enums.BATCH_ORDER_WITH_CARD_PAYMENT:
                    batch_order.generate_orders()

                expected_vouchers = [
                    order.voucher.code for order in batch_order.orders.all()
                ]

                vouchers = batch_order.vouchers

                self.assertEqual(vouchers, expected_vouchers)

    def test_models_batch_order_cancel_orders(self):
        """
        When we cancel a batch order that was completed, the generated orders should be canceled
        and the voucher codes should be deleted. It's the only state where we have orders and
        vouchers available.
        """
        batch_order = factories.BatchOrderFactory(
            state=enums.BATCH_ORDER_STATE_COMPLETED
        )

        batch_order.generate_orders()
        # Store vouchers
        voucher_codes = batch_order.vouchers
        batch_order.flow.cancel()
        batch_order.cancel_orders()

        self.assertEqual(batch_order.state, enums.BATCH_ORDER_STATE_CANCELED)
        self.assertFalse(
            batch_order.orders.exclude(state=enums.ORDER_STATE_CANCELED).exists()
        )
        self.assertFalse(models.Voucher.objects.filter(code__in=voucher_codes).exists())
        # Calling the property vouchers now should return an empty list
        self.assertEqual(batch_order.vouchers, [])

    def test_models_batch_order_is_paid_quote_has_not_received_purchase_order(self):
        """
        When the quote related to the batch order has not received purchase order, it
        should return False and not considered as paid.
        """
        batch_order = factories.BatchOrderFactory(
            state=enums.BATCH_ORDER_STATE_ASSIGNED,
            payment_method=enums.BATCH_ORDER_WITH_PURCHASE_ORDER,
        )
        batch_order.freeze_total("100.00")
        batch_order.quote.has_purchase_order = False

        self.assertFalse(batch_order.is_paid)

    def test_models_batch_order_is_paid_quote_has_received_purchase_order(self):
        """
        When the quote related to the batch order has received the purchase order, it should
        be considered as paid.
        """
        batch_order = factories.BatchOrderFactory(
            state=enums.BATCH_ORDER_STATE_QUOTED,
            payment_method=enums.BATCH_ORDER_WITH_PURCHASE_ORDER,
        )

        batch_order.freeze_total("100.00")
        batch_order.quote.tag_organization_signed_on()
        batch_order.quote.tag_has_purchase_order("ABC-test")

        self.assertIsNotNone(batch_order.quote.purchase_order_reference)
        self.assertTrue(batch_order.quote.has_purchase_order)
        self.assertTrue(batch_order.is_paid)

    def test_models_batch_order_is_paid_with_bank_transfer_not_confirmed(self):
        """
        When the batch order's payment method is with bank transfer and the transfer has not been
        confirmed,  `is_paid` should return False.
        """
        batch_order = factories.BatchOrderFactory(
            state=enums.BATCH_ORDER_STATE_PENDING,
            payment_method=enums.BATCH_ORDER_WITH_BANK_TRANSFER,
        )

        self.assertFalse(batch_order.is_paid)

    def test_models_batch_order_is_paid_with_bank_transfer(self):
        """
        When the batch order's payment method is with bank transfer and the transfer has been
        confirmed, `is_paid` should return True.
        """
        batch_order = factories.BatchOrderFactory(
            state=enums.BATCH_ORDER_STATE_PENDING,
            payment_method=enums.BATCH_ORDER_WITH_BANK_TRANSFER,
        )
        # Create the transaction and the child invoice
        validate_success_payment(batch_order)

        self.assertTrue(batch_order.is_paid)

    def test_models_batch_order_is_paid_when_batch_order_is_voluntarily_free(self):
        """
        The property `is_paid` should return True when the batch order is free.
        """
        for payment_method, _ in enums.BATCH_ORDER_PAYMENT_METHOD_CHOICES:
            with self.subTest(payment_method=payment_method):
                batch_order = factories.BatchOrderFactory(
                    state=enums.BATCH_ORDER_STATE_QUOTED, payment_method=payment_method
                )
                batch_order.freeze_total("0", is_free=True)
                if payment_method in [
                    enums.BATCH_ORDER_WITH_CARD_PAYMENT,
                    enums.BATCH_ORDER_WITH_BANK_TRANSFER,
                ]:
                    self.assertTrue(batch_order.is_paid)
                else:  # with purchase order
                    batch_order.quote.tag_has_purchase_order("ABC")
                    self.assertTrue(batch_order.is_paid)

    def test_models_batch_order_when_product_has_no_quote_definition(self):
        """
        When the product has not quote definition, it should not be possible to create
        the batch order
        """
        offering = factories.OfferingFactory(
            product__contract_definition_batch_order=factories.ContractDefinitionFactory(),
            product__quote_definition=None,
        )

        with self.assertRaises(ValidationError) as context:
            factories.BatchOrderFactory(
                owner=factories.UserFactory(), offering=offering
            )

        self.assertTrue(
            "Your product doesn't have a quote definition attached, "
            "aborting create batch order." in str(context.exception)
        )

    def test_models_batch_order_when_product_has_no_contract_definition_for_batch_order(
        self,
    ):
        """
        When the product has not contract definition for batch order, it should not be possible
        to create the batch order
        """
        offering = factories.OfferingFactory(
            product__contract_definition_batch_order=None,
            product__contract_definition_order=factories.ContractDefinitionFactory(),
            product__quote_definition=factories.QuoteDefinitionFactory(),
        )

        with self.assertRaises(ValidationError) as context:
            factories.BatchOrderFactory(
                owner=factories.UserFactory(), offering=offering
            )

        self.assertTrue(
            "Your product doesn't have a contract definition for batch orders attached, "
            "aborting create batch order." in str(context.exception)
        )

    def test_models_batch_order_get_equivalent_course_run_dates(self):
        """
        Check that batch order's product dates are processed
        by aggregating target course runs dates as expected.
        """
        earliest_start_date = django_timezone.now() - timedelta(days=1)
        latest_end_date = django_timezone.now() + timedelta(days=2)
        latest_enrollment_start_date = django_timezone.now() - timedelta(days=2)
        earliest_enrollment_end_date = django_timezone.now() + timedelta(days=1)
        courses = (
            factories.CourseRunFactory(
                start=earliest_start_date,
                end=latest_end_date,
                enrollment_start=latest_enrollment_start_date - timedelta(days=1),
                enrollment_end=earliest_enrollment_end_date + timedelta(days=1),
            ).course,
            factories.CourseRunFactory(
                start=earliest_start_date + timedelta(days=1),
                end=latest_end_date - timedelta(days=1),
                enrollment_start=latest_enrollment_start_date,
                enrollment_end=earliest_enrollment_end_date,
            ).course,
        )
        product = factories.ProductFactory(
            target_courses=courses,
            quote_definition=factories.QuoteDefinitionFactory(),
            contract_definition_batch_order=factories.ContractDefinitionFactory(
                name=enums.PROFESSIONAL_TRAINING_AGREEMENT_UNICAMP
            ),
        )
        batch_order = factories.BatchOrderFactory(offering__product=product)

        expected_result = {
            "start": earliest_start_date,
            "end": latest_end_date,
            "enrollment_start": latest_enrollment_start_date,
            "enrollment_end": earliest_enrollment_end_date,
        }

        self.assertEqual(batch_order.get_equivalent_course_run_dates(), expected_result)

    def test_models_batch_order_can_confirm_quote_when_canceled(self):
        """Should return False when batch order is canceled."""
        batch_order = factories.BatchOrderFactory(
            state=enums.BATCH_ORDER_STATE_CANCELED
        )

        self.assertFalse(batch_order.can_confirm_quote())

    def test_models_batch_order_can_confirm_quote_without_quote(self):
        """Should return False when batch order has no quote."""
        batch_order = factories.BatchOrderFactory()
        # Ensure no quote exists
        if hasattr(batch_order, "quote"):
            batch_order.quote.delete()

        self.assertFalse(batch_order.can_confirm_quote())

    def test_models_batch_order_can_confirm_quote_when_already_signed(self):
        """Should return False when quote is already signed by organization."""
        batch_order = factories.BatchOrderFactory()
        batch_order.init_flow()
        batch_order.quote.organization_signed_on = django_timezone.now()
        batch_order.quote.save()

        self.assertFalse(batch_order.can_confirm_quote())

    def test_models_batch_order_can_confirm_quote_when_total_set(self):
        """Should return False when batch order total is already set."""
        batch_order = factories.BatchOrderFactory()
        factories.UserOrganizationAccessFactory(
            organization=batch_order.organization, role=enums.OWNER
        )
        batch_order.init_flow()
        batch_order.total = 100
        batch_order.save()

        self.assertFalse(batch_order.can_confirm_quote())

    def test_models_batch_order_can_confirm_quote_success(self):
        """Should return True when all conditions are met."""
        for state, _ in enums.BATCH_ORDER_STATE_CHOICES:
            with self.subTest(state=state):
                batch_order = factories.BatchOrderFactory(state=state)
                if state in (
                    enums.BATCH_ORDER_STATE_DRAFT,
                    enums.BATCH_ORDER_STATE_CANCELED,
                ):
                    continue

                batch_order.quote.organization_signed_on = None
                batch_order.total = None
                batch_order.quote.save()

                self.assertTrue(batch_order.can_confirm_quote())

    def test_models_batch_order_can_confirm_purchase_order(self):
        """
        When the batch order uses purchase order, quote is signed, total is set,
        and purchase order not yet received, can_confirm_purchase_order should return True.
        """
        batch_order = factories.BatchOrderFactory(
            state=enums.BATCH_ORDER_STATE_QUOTED,
            payment_method=enums.BATCH_ORDER_WITH_PURCHASE_ORDER,
        )
        batch_order.freeze_total("100.00")

        self.assertTrue(batch_order.can_confirm_purchase_order())

    def test_models_batch_order_can_confirm_purchase_order_not_purchase_order_method(
        self,
    ):
        """
        When the batch order does not use purchase order payment method,
        can_confirm_purchase_order should return False.
        """
        batch_order = factories.BatchOrderFactory(
            state=enums.BATCH_ORDER_STATE_QUOTED,
            payment_method=enums.BATCH_ORDER_WITH_BANK_TRANSFER,
        )
        batch_order.freeze_total("100.00")

        self.assertFalse(batch_order.can_confirm_purchase_order())

    def test_models_batch_order_can_confirm_purchase_order_already_received(self):
        """
        When the purchase order is already received,
        can_confirm_purchase_order should return False.
        """
        batch_order = factories.BatchOrderFactory(
            state=enums.BATCH_ORDER_STATE_QUOTED,
            payment_method=enums.BATCH_ORDER_WITH_PURCHASE_ORDER,
        )
        batch_order.freeze_total("100.00")
        batch_order.quote.tag_has_purchase_order(
            purchase_order_reference="test_reference"
        )

        self.assertFalse(batch_order.can_confirm_purchase_order())

    def test_models_batch_order_freeze_total_with_bank_transfer_method_total_amount_0(
        self,
    ):
        """
        When the batch order uses bank transfer payment method and the total of the
        order is 0, the method `can_submit_for_signature` should return True
        """
        batch_order = factories.BatchOrderFactory(
            state=enums.BATCH_ORDER_STATE_QUOTED,
            payment_method=enums.BATCH_ORDER_WITH_BANK_TRANSFER,
        )
        batch_order.freeze_total("0.00", is_free=True)

        self.assertTrue(batch_order.can_submit_for_signature())

    def test_models_batch_order_can_confirm_bank_transfer_with_bank_transfer_method(
        self,
    ):
        """
        When the batch order uses bank transfer payment method and is eligible
        for payment validation, can_confirm_bank_transfer should return True.
        """
        batch_order = factories.BatchOrderFactory(
            state=enums.BATCH_ORDER_STATE_PENDING,
            payment_method=enums.BATCH_ORDER_WITH_BANK_TRANSFER,
        )

        self.assertTrue(batch_order.can_confirm_bank_transfer())

    def test_models_batch_order_confirm_bank_transfer_state_signing_without_buyer_signature_yet(
        self,
    ):
        """
        To fix a bug on the available action to confirm the bank transfer when the buyer has not
        yet signed the contract but it was submitted for signature at the provider.
        The actual behavior updates the flow of the batch order to `signing` when submitting to
        signature. Thus, it was possible to confirm the bank transfer and we must avoid it.
        So when the batch order uses bank transfer payment method but the contract is not signed by
        the buyer yet, `can_confirm_bank_transfer` should return False.
        """
        batch_order = factories.BatchOrderFactory(
            state=enums.BATCH_ORDER_STATE_TO_SIGN,
            payment_method=enums.BATCH_ORDER_WITH_BANK_TRANSFER,
        )
        # With the factory and by submitting to signature, the state transitions to `signing`
        self.assertTrue(batch_order.state, enums.BATCH_ORDER_STATE_SIGNING)
        self.assertIsNone(batch_order.contract.student_signed_on)
        self.assertFalse(batch_order.can_confirm_bank_transfer())

    def test_models_batch_order_can_confirm_bank_transfer_with_other_payment_method(
        self,
    ):
        """
        When the batch order does not use bank transfer payment method,
        can_confirm_bank_transfer should return False.
        """
        batch_order = factories.BatchOrderFactory(
            state=enums.BATCH_ORDER_STATE_PENDING,
            payment_method=enums.BATCH_ORDER_WITH_CARD_PAYMENT,
        )

        self.assertFalse(batch_order.can_confirm_bank_transfer())

    def test_models_batch_order_can_submit_for_signature_not_signable(self):
        """
        When the batch order is not signable, can_submit_for_signature should return False.
        """
        batch_order = factories.BatchOrderFactory(
            state=enums.BATCH_ORDER_STATE_DRAFT,
        )

        self.assertFalse(batch_order.can_submit_for_signature())

    def test_models_batch_order_can_submit_for_signature_signable(self):
        """
        When the batch order is signable and has no offering rules,
        can_submit_for_signature should return True.
        """
        batch_order = factories.BatchOrderFactory(
            state=enums.BATCH_ORDER_STATE_QUOTED,
        )
        batch_order.freeze_total("100.00")

        self.assertTrue(batch_order.can_submit_for_signature())

    def test_models_batch_order_can_submit_for_signature_with_offering_rule_enough_seats(
        self,
    ):
        """
        When the batch order has an offering rule with enough available seats,
        can_submit_for_signature should return True.
        """
        batch_order = factories.BatchOrderFactory(
            state=enums.BATCH_ORDER_STATE_QUOTED,
            nb_seats=5,
        )
        batch_order.freeze_total("100.00")
        offering_rule = factories.OfferingRuleFactory(
            course_product_relation=batch_order.offering,
            nb_seats=10,
        )
        batch_order.offering_rules.add(offering_rule)

        self.assertTrue(batch_order.can_submit_for_signature())

    def test_models_batch_order_can_submit_for_signature_with_offering_rule_not_enough_seats(
        self,
    ):
        """
        When the batch order has an offering rule without enough available seats
        and no alternative offering rule exists, can_submit_for_signature should return False.
        """
        batch_order = factories.BatchOrderFactory(
            state=enums.BATCH_ORDER_STATE_QUOTED,
            nb_seats=10,
        )
        batch_order.freeze_total("100.00")
        offering_rule = factories.OfferingRuleFactory(
            course_product_relation=batch_order.offering,
            nb_seats=5,
        )
        batch_order.offering_rules.add(offering_rule)

        self.assertFalse(batch_order.can_submit_for_signature())

    def test_models_batch_order_can_submit_for_signature_not_transition_completed_called_twice(
        self,
    ):
        """
        When submit_for_signature is called twice on a batch order using the purchase order
        payment method, the order should not transition to completed until the buyer signs
        the contract.
        This test covers a bug where a second invitation link was requested before the
        contract was signed. Because `batch_order.flow.update()` runs after submission,
        a missing check in `is_paid` allowed the order to complete without the buyer's signature.
        """
        # Simulate the first submission to signature of the contract by using `to_sign` state
        batch_order = factories.BatchOrderFactory(
            state=enums.BATCH_ORDER_STATE_TO_SIGN,
            payment_method=enums.BATCH_ORDER_WITH_PURCHASE_ORDER,
        )

        # Batch order should be in state `signing` because the invitation has been sent
        self.assertEqual(batch_order.state, enums.BATCH_ORDER_STATE_SIGNING)

        # Let's request another time the invitation link but the buyer does not sign it
        batch_order.submit_for_signature()

        # The batch order should stay in state `signing` because no signature of buyer yet
        self.assertEqual(batch_order.state, enums.BATCH_ORDER_STATE_SIGNING)
        # The batch order should be considered as paid because purchase reference
        # is set, but it should not yet be in state `completed`
        self.assertTrue(batch_order.is_paid)

        # Let's put the values that simulates the signature of the buyer
        batch_order.contract.submitted_for_signature_on = django_timezone.now()
        batch_order.contract.student_signed_on = django_timezone.now()
        batch_order.save()

        # Calling update should allow the batch order to bet state `completed`
        batch_order.flow.update()
        self.assertEqual(batch_order.state, enums.BATCH_ORDER_STATE_COMPLETED)

    def test_models_batch_order_is_signed_by_buyer(self):
        """
        The property `is_signed_by_buyer` should return True when the contract has a
        signature backend reference and a timestamp in the field `student_signed_on`.
        We changed this property because previously we checked if both `submitted_for_signature_on`
        and `student_signed_on` were not None, but once the organization signs as well,
        `submitted_for_signature_on` becomes None, causing the property to return False even when
        the student has signed. We now check if the contract has a signature backend
        reference and a value for `student_signed_on`.
        """
        batch_order = factories.BatchOrderFactory(
            state=enums.BATCH_ORDER_STATE_TO_SIGN,
        )
        # Set the contract as just submitted
        self.assertFalse(batch_order.is_signed_by_buyer)

        # Set contract as signed by buyer
        batch_order.contract.student_signed_on = django_timezone.now()
        batch_order.contract.save()

        self.assertTrue(batch_order.is_signed_by_buyer)

        # Set contract as fully signed
        batch_order.contract.submitted_for_signature_on = None
        batch_order.contract.organization_signed_on = django_timezone.now()
        batch_order.contract.save()

        self.assertTrue(batch_order.is_signed_by_buyer)

    def test_models_batch_order_can_submit_for_signature_already_signed_by_buyer(self):
        """
        When the batch order is already signed by the buyer,
        can_submit_for_signature should return False.
        """
        batch_order = factories.BatchOrderFactory(
            state=enums.BATCH_ORDER_STATE_SIGNING,
        )
        # Set contract as signed by buyer
        batch_order.contract.submitted_for_signature_on = django_timezone.now()
        batch_order.contract.student_signed_on = django_timezone.now()
        batch_order.contract.save()

        self.assertTrue(batch_order.is_signed_by_buyer)
        self.assertFalse(batch_order.can_submit_for_signature())

    def test_models_batch_order_can_submit_for_signature_state_pending(self):
        """
        When the batch order is in PENDING state,
        can_submit_for_signature should return False even if signable.
        """
        batch_order = factories.BatchOrderFactory(
            state=enums.BATCH_ORDER_STATE_PENDING,
        )

        self.assertFalse(batch_order.can_submit_for_signature())

    def test_models_batch_order_can_submit_for_signature_with_purchase_order_and_orders_generated(
        self,
    ):
        """
        When the batch order with purchase order payment method has orders generated, it
        should be possible to submit for signature the agreement.
        """
        batch_order = factories.BatchOrderFactory(
            state=enums.BATCH_ORDER_STATE_QUOTED,
            payment_method=enums.BATCH_ORDER_WITH_PURCHASE_ORDER,
            nb_seats=2,
        )
        batch_order.quote.tag_organization_signed_on()
        batch_order.quote.tag_has_purchase_order("ABC-reference-test")

        self.assertTrue(batch_order.has_orders_generated)
        self.assertTrue(batch_order.can_submit_for_signature())

    def test_models_batch_order_can_submit_for_signature_purchase_order_and_orders_not_generated(
        self,
    ):
        """
        When the batch order with purchase order payment method does not have the orders
        generated yet, it should not yet be possible to submit for signature the agreement.
        """
        batch_order = factories.BatchOrderFactory(
            state=enums.BATCH_ORDER_STATE_QUOTED,
            payment_method=enums.BATCH_ORDER_WITH_PURCHASE_ORDER,
        )
        batch_order.quote.tag_organization_signed_on()
        batch_order.quote.has_purchase_order = True
        batch_order.quote.purchase_order_reference = "ABC-reference-test"
        batch_order.quote.save()

        self.assertFalse(batch_order.has_orders_generated)
        self.assertFalse(batch_order.can_submit_for_signature())

    def test_models_batch_order_can_generate_orders_when_no_orders_but_purchase_reference_set(
        self,
    ):
        """
        When the batch order is with purchase order payment method and the reference is set and
        the agreement is not yet signed by the buyer,`can_generate_orders` should return True.
        """
        batch_order = factories.BatchOrderFactory(
            state=enums.BATCH_ORDER_STATE_QUOTED,
            payment_method=enums.BATCH_ORDER_WITH_PURCHASE_ORDER,
        )
        batch_order.quote.tag_organization_signed_on()

        self.assertFalse(batch_order.can_generate_orders())

        batch_order.quote.has_purchase_order = True
        batch_order.quote.purchase_order_reference = "ABC-reference-test"
        batch_order.quote.save()

        self.assertFalse(batch_order.is_signed_by_buyer)
        self.assertTrue(batch_order.can_generate_orders())

    def test_models_batch_order_can_generate_orders_not_completed(self):
        """
        When the batch order is not in COMPLETED state,
        can_generate_orders should return False.
        """
        batch_order = factories.BatchOrderFactory(
            state=enums.BATCH_ORDER_STATE_PENDING,
            payment_method=enums.BATCH_ORDER_WITH_BANK_TRANSFER,
        )

        self.assertFalse(batch_order.can_generate_orders())

    def test_models_batch_order_can_generate_orders_orders_already_generated(self):
        """
        When the batch order already has orders generated,
        can_generate_orders should return False.
        """
        batch_order = factories.BatchOrderFactory(
            state=enums.BATCH_ORDER_STATE_COMPLETED,
            payment_method=enums.BATCH_ORDER_WITH_PURCHASE_ORDER,
        )
        # Orders are already generated by the factory in COMPLETED state

        self.assertFalse(batch_order.can_generate_orders())

    def test_models_batch_order_can_generate_orders_when_canceled(self):
        """
        When the batch order is canceled, the property `can_generate_orders`
        should return False with every payment method.
        """
        for payment_method, _ in enums.BATCH_ORDER_PAYMENT_METHOD_CHOICES:
            with self.subTest(payment_method=payment_method):
                batch_order = factories.BatchOrderFactory(
                    state=enums.BATCH_ORDER_STATE_QUOTED, payment_method=payment_method
                )
                batch_order.flow.cancel()

                self.assertFalse(batch_order.can_generate_orders())

    def test_models_batch_order_available_admin_actions(self):
        """
        The available_admin_actions method should return a dictionary with the correct
        boolean values for each action based on the batch order state.
        """
        batch_order = factories.BatchOrderFactory()

        actions = batch_order.available_admin_actions

        self.assertEqual(
            [
                "confirm_quote",
                "download_quote",
                "confirm_purchase_order",
                "confirm_bank_transfer",
                "submit_for_signature",
                "generate_orders",
                "cancel",
                "next_action",
            ],
            list(actions.keys()),
        )

    def test_models_batch_order_available_client_actions(self):
        """
        The available_client_actions method should return a dictionary with the correct
        boolean values for each action based on the batch order state.
        """
        batch_order = factories.BatchOrderFactory()

        actions = batch_order.available_client_actions

        self.assertEqual(
            [
                "confirm_quote",
                "download_quote",
                "confirm_purchase_order",
                "confirm_bank_transfer",
                "submit_for_signature",
                "next_action",
            ],
            list(actions.keys()),
        )

    def test_models_batch_order_total_per_trainee_property(self):
        """
        It should return the total per trainee as a string. It should only return two numbers
        after the comma. If the total is not set, it should return an empty string.
        """
        # The factory always sets the total to 100.00 once batch order quote is confirmed.
        batch_order = factories.BatchOrderFactory(
            payment_method=enums.BATCH_ORDER_WITH_PURCHASE_ORDER,
            state=enums.BATCH_ORDER_STATE_SIGNING,
            nb_seats=2,
        )
        self.assertEqual(Decimal("50.00"), batch_order.total_per_trainee)

        batch_order = factories.BatchOrderFactory(
            payment_method=enums.BATCH_ORDER_WITH_PURCHASE_ORDER,
            state=enums.BATCH_ORDER_STATE_SIGNING,
            nb_seats=13,
        )

        self.assertEqual(Decimal("7.69"), batch_order.total_per_trainee)

        batch_order = factories.BatchOrderFactory(
            payment_method=enums.BATCH_ORDER_WITH_PURCHASE_ORDER,
            state=enums.BATCH_ORDER_STATE_ASSIGNED,
            nb_seats=2,
        )

        self.assertEqual("", batch_order.total_per_trainee)

    def test_models_batch_order_abort_signing_procedure_missing_contract(self):
        """
        It should not be possible to call `abort_signing_procedure` when the contract is
        missing for a batch order. It must raise a `ValidationError`.
        """
        batch_order = factories.BatchOrderFactory(state=enums.BATCH_ORDER_STATE_DRAFT)

        with self.assertRaises(ValidationError) as context:
            batch_order.abort_signing_procedure()

        self.assertTrue("The batch order has no contract." in str(context.exception))

    def test_models_batch_order_abort_signing_procedure_not_submitted_to_signature_yet(
        self,
    ):
        """
        It should not be possible to call `abort_signing_procedure` when the contract is not yet
        submitted to signature at the provider. It must raise a `ValidationError`.
        """
        batch_order = factories.BatchOrderFactory(state=enums.BATCH_ORDER_STATE_QUOTED)

        with self.assertRaises(ValidationError) as context:
            batch_order.abort_signing_procedure()

        self.assertTrue(
            "Cannot abort the signature procedure, the contract was not yet submitted."
            in str(context.exception)
        )

    def test_models_batch_order_abort_signing_procedure_when_fully_signed(self):
        """
        It should not be possible to call `abort_signing_procedure` when the contract is
        already fully signed. It must raise a `ValidationError`.
        """
        batch_order = factories.BatchOrderFactory(
            state=enums.BATCH_ORDER_STATE_COMPLETED
        )

        with self.assertRaises(ValidationError) as context:
            batch_order.abort_signing_procedure()

        self.assertTrue(
            "The contract is already fully signed, the procedure is already stopped"
            in str(context.exception)
        )

    def test_models_batch_order_property_is_ready_for_payment(self):
        """
        When the batch order with `card_payment` method is in state `signing`,
        `pending`, `process_payment` or `failed_payment`, the property `is_ready_for_payment`
        should return True, otherwise False.
        """
        for state, _ in enums.BATCH_ORDER_STATE_CHOICES:
            with self.subTest(state=state):
                batch_order = factories.BatchOrderFactory(
                    state=state,
                    payment_method=enums.BATCH_ORDER_WITH_CARD_PAYMENT,
                )
                if state in [
                    enums.BATCH_ORDER_STATE_SIGNING,
                    enums.BATCH_ORDER_STATE_PENDING,
                    enums.BATCH_ORDER_STATE_FAILED_PAYMENT,
                    enums.BATCH_ORDER_STATE_PROCESS_PAYMENT,
                ]:
                    self.assertTrue(batch_order.is_ready_for_payment)
                else:
                    self.assertFalse(batch_order.is_ready_for_payment)

    def test_models_batch_order_seats_to_own(self):
        """
        The property `seats_to_own` should return an integer about the amount of seats
        available on a batch order that is in `completed` state.
        """
        batch_order = factories.BatchOrderFactory(
            state=enums.BATCH_ORDER_STATE_COMPLETED,
            payment_method=enums.BATCH_ORDER_WITH_PURCHASE_ORDER,
            nb_seats=10,
        )

        # We should find that there is 10 available seats since no orders were claimed
        self.assertEqual(batch_order.seats_to_own, batch_order.nb_seats)

        order = batch_order.orders.first()
        order.owner = factories.UserFactory()
        order.save()
        order.flow.update()

        # Empty cache property value
        del batch_order.seats_to_own

        # There should be only 9 seats available
        self.assertEqual(batch_order.seats_to_own, 9)

    def test_models_batch_order_seats_owned(self):
        """
        The property `seats_owned` should return an integer about the amount of seats
        claimed on a batch order that is in `completed` state
        """
        batch_order = factories.BatchOrderFactory(
            state=enums.BATCH_ORDER_STATE_COMPLETED,
            payment_method=enums.BATCH_ORDER_WITH_PURCHASE_ORDER,
            nb_seats=3,
        )

        # We should get 0 in return
        self.assertEqual(batch_order.seats_owned, 0)

        order = batch_order.orders.first()
        order.owner = factories.UserFactory()
        order.save()
        order.flow.update()

        # Empty cache property value
        del batch_order.seats_owned

        # There should only be 1 seat taken
        self.assertEqual(batch_order.seats_owned, 1)

    def test_models_batch_order_is_free_property(self):
        """
        The property `is_free` should return whether a batch order is voluntarily free or not.
        """
        # Cases where the price is voluntarily free
        for payment_method, _ in enums.BATCH_ORDER_PAYMENT_METHOD_CHOICES:
            for value in ["0", "0.00"]:
                with self.subTest(payment_method=payment_method, value=value):
                    batch_order = factories.BatchOrderFactory(
                        nb_seats=1,
                        payment_method=payment_method,
                        state=enums.BATCH_ORDER_STATE_QUOTED,
                    )
                    batch_order.freeze_total(value, is_free=True)

                    self.assertTrue(batch_order.is_free)

        # Cases where the price is not free of a simple batch order
        for payment_method, _ in enums.BATCH_ORDER_PAYMENT_METHOD_CHOICES:
            for value in ["0.01", "1"]:
                with self.subTest(payment_method=payment_method, value=value):
                    batch_order = factories.BatchOrderFactory(
                        nb_seats=1,
                        payment_method=payment_method,
                        state=enums.BATCH_ORDER_STATE_QUOTED,
                    )
                    batch_order.freeze_total(value)

                    self.assertFalse(batch_order.is_free)
