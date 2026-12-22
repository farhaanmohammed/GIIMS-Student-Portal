"""Role and centre-scoping matrix for the payment-domain services."""

from decimal import Decimal

from django.core.exceptions import PermissionDenied
from django.urls import reverse
from django.utils import timezone

from apps.admissions.models import Admission
from apps.payments.models import AdvanceCredit, Payment, PaymentReversal, Refund
from apps.payments.services import (
    decide_payment_reversal,
    decide_refund,
    record_payment,
    request_payment_reversal,
    request_refund,
)
from apps.payments.tests.factories import PaymentTestBase

REASON = "Documented business reason for this permission-matrix test."


class PaymentRoleMatrixTests(PaymentTestBase):
    def setUp(self):
        super().setUp()
        self.plan = self.make_approved_plan()
        self.admission = self.plan.admission
        self.outsider_accounts = self._make_accounts("outsider_matrix", self.other_centre)

    def _make_accounts(self, username, centre):
        from apps.fees.tests.factories import make_user

        user = make_user(username, role="ACCOUNTS")
        user.centres.add(centre)
        return user

    def record(self, *, actor=None, admission=None, centre=None, **overrides):
        kwargs = {
            "amount": Decimal("1000.00"),
            "paid_on": timezone.localdate(),
            "mode": "CASH",
            "collection_centre": centre or self.centre,
            "actor": actor or self.accounts,
        }
        kwargs.update(overrides)
        return record_payment(admission or self.admission, **kwargs)

    # -- recording ---------------------------------------------------------
    def test_admin_management_and_accounts_can_record_payments(self):
        for actor in (self.admin, self.management, self.accounts):
            with self.subTest(role=actor.role):
                admission = self.make_admission()
                self.make_approved_plan(admission=admission, actor=self.admin)
                payment = self.record(admission=admission, actor=actor)
                self.assertEqual(payment.status, Payment.Status.POSTED)
                self.assertEqual(payment.recorded_by, actor)

    def test_admissions_staff_cannot_record_payments(self):
        with self.assertRaises(PermissionDenied):
            self.record(actor=self.admissions)

        self.assertFalse(Payment.objects.exists())

    def test_anonymous_actor_cannot_record_payments(self):
        from django.contrib.auth.models import AnonymousUser

        with self.assertRaises(PermissionDenied):
            self.record(actor=AnonymousUser())

    def test_cross_centre_actor_cannot_record_a_payment(self):
        with self.assertRaises(PermissionDenied):
            self.record(actor=self.outsider_accounts)

        self.assertFalse(Payment.objects.exists())

    def test_collection_centre_must_be_accessible_to_the_actor(self):
        # Accounts can see the admission's centre but not the centre that
        # physically collected the money.
        with self.assertRaises(PermissionDenied):
            self.record(centre=self.other_centre, actor=self.accounts)

        self.assertFalse(Payment.objects.exists())

    def test_collection_centre_may_differ_from_the_admission_centre(self):
        self.accounts.centres.add(self.other_centre)

        payment = self.record(centre=self.other_centre)

        self.assertEqual(payment.centre, self.other_centre)
        self.assertEqual(payment.admission.centre, self.centre)
        self.assertEqual(payment.receipt.centre, self.other_centre)

    def test_payment_requires_an_enrolled_admission(self):
        admission = self.make_admission(status=Admission.Status.ENQUIRED)
        self.make_plan_row(admission=admission, status="APPROVED")

        with self.assertRaisesMessage(ValueError, "enrolled admission"):
            self.record(admission=admission)

    def test_payment_requires_an_approved_fee_plan(self):
        admission = self.make_admission()
        self.make_plan_row(admission=admission, status="DRAFT")

        with self.assertRaisesMessage(ValueError, "approved fee plan is required"):
            self.record(admission=admission)

    # -- refunds -----------------------------------------------------------
    def make_lot(self):
        payment = record_payment(
            self.admission,
            amount=Decimal("250000.00"),
            paid_on=timezone.localdate(),
            mode="CASH",
            collection_centre=self.centre,
            actor=self.accounts,
        )
        return AdvanceCredit.objects.get(source_payment=payment)

    def test_accounts_can_request_but_not_decide_refunds(self):
        lot = self.make_lot()
        refund = request_refund(
            lot,
            amount=Decimal("1000.00"),
            reason=REASON,
            mode="CASH",
            actor=self.accounts,
            request_key="matrix-refund",
        )
        self.assertEqual(refund.status, Refund.Status.PENDING)

        with self.assertRaises(PermissionDenied):
            decide_refund(refund, approve=True, actor=self.accounts)

    def test_admissions_staff_cannot_request_or_decide_refunds(self):
        lot = self.make_lot()

        with self.assertRaises(PermissionDenied):
            request_refund(
                lot,
                amount=Decimal("1000.00"),
                reason=REASON,
                mode="CASH",
                actor=self.admissions,
                request_key="matrix-admissions-refund",
            )

        refund = request_refund(
            lot,
            amount=Decimal("1000.00"),
            reason=REASON,
            mode="CASH",
            actor=self.accounts,
            request_key="matrix-admissions-decide",
        )
        with self.assertRaises(PermissionDenied):
            decide_refund(refund, approve=True, actor=self.admissions)

    def test_cross_centre_accounts_cannot_request_a_refund(self):
        lot = self.make_lot()

        with self.assertRaises(PermissionDenied):
            request_refund(
                lot,
                amount=Decimal("1000.00"),
                reason=REASON,
                mode="CASH",
                actor=self.outsider_accounts,
                request_key="cross-centre-refund",
            )

        self.assertFalse(Refund.objects.exists())

    def test_admin_and_management_decide_refunds_across_centres(self):
        # ADMIN/MANAGEMENT are documented all-centre roles; the gate on the
        # decision path is the role, not a centre assignment.
        lot = self.make_lot()
        for index, actor in enumerate((self.admin, self.management)):
            refund = request_refund(
                lot,
                amount=Decimal("1000.00"),
                reason=REASON,
                mode="CASH",
                actor=self.accounts,
                request_key=f"cross-centre-approve-{index}",
            )
            decided = decide_refund(refund, approve=True, actor=actor)
            self.assertEqual(decided.status, Refund.Status.APPROVED)
            self.assertEqual(decided.decided_by, actor)

    # -- reversals ---------------------------------------------------------
    def test_accounts_can_request_but_not_decide_reversals(self):
        payment = self.record()
        reversal = request_payment_reversal(
            payment, reason=REASON, actor=self.accounts, request_key="matrix-reversal"
        )
        self.assertEqual(reversal.status, PaymentReversal.Status.PENDING)

        with self.assertRaises(PermissionDenied):
            decide_payment_reversal(reversal, approve=True, actor=self.accounts)

    def test_admissions_staff_cannot_request_or_decide_reversals(self):
        payment = self.record()

        with self.assertRaises(PermissionDenied):
            request_payment_reversal(
                payment,
                reason=REASON,
                actor=self.admissions,
                request_key="matrix-admissions-reversal",
            )

        reversal = request_payment_reversal(
            payment,
            reason=REASON,
            actor=self.accounts,
            request_key="matrix-admissions-decide-reversal",
        )
        with self.assertRaises(PermissionDenied):
            decide_payment_reversal(reversal, approve=True, actor=self.admissions)

    def test_cross_centre_accounts_cannot_request_a_reversal(self):
        payment = self.record()

        with self.assertRaises(PermissionDenied):
            request_payment_reversal(
                payment,
                reason=REASON,
                actor=self.outsider_accounts,
                request_key="cross-centre-reversal",
            )

        self.assertFalse(PaymentReversal.objects.exists())

    def test_delegated_accounts_refund_approval_is_centre_and_capability_scoped(self):
        approver_accounts = self._make_accounts("approver_accounts_refund", self.centre)
        lot = self.make_lot()
        refund = request_refund(
            lot,
            amount=Decimal("1000.00"),
            reason=REASON,
            mode="CASH",
            actor=self.accounts,
            request_key="delegated-refund-1",
        )

        # Without flag: blocked
        with self.assertRaises(PermissionDenied):
            decide_refund(refund, approve=True, actor=approver_accounts)

        # Self-approval blocked even with flag (maker-checker)
        self.accounts.can_approve_refunds = True
        self.accounts.save(update_fields=["can_approve_refunds"])
        with self.assertRaises(PermissionDenied):
            decide_refund(refund, approve=True, actor=self.accounts)

        # Second delegated accounts user on same centre can decide; other queues read-only
        approver_accounts.can_approve_refunds = True
        approver_accounts.save(update_fields=["can_approve_refunds"])

        self.client.force_login(approver_accounts)
        refund_list_resp = self.client.get(reverse("payments:refund_list"))
        self.assertEqual(refund_list_resp.status_code, 200)
        self.assertTrue(refund_list_resp.context["can_decide"])
        self.assertContains(refund_list_resp, "Submit decision")

        rev_list_resp = self.client.get(reverse("payments:reversal_list"))
        self.assertEqual(rev_list_resp.status_code, 200)
        self.assertFalse(rev_list_resp.context["can_decide"])

        due_list_resp = self.client.get(reverse("fees:due_date_request_list"))
        self.assertEqual(due_list_resp.status_code, 200)
        self.assertFalse(due_list_resp.context["can_decide"])

        resp = self.client.post(
            reverse("payments:refund_decide", args=[refund.pk]),
            {"decision": "approve", "note": "Approved by delegated accounts."},
        )
        self.assertRedirects(resp, reverse("payments:refund_list"))
        refund.refresh_from_db()
        self.assertEqual(refund.status, Refund.Status.APPROVED)
        self.assertEqual(refund.decided_by, approver_accounts)

        # Foreign-centre ACCOUNTS user with flag still blocked
        refund_2 = request_refund(
            lot,
            amount=Decimal("500.00"),
            reason=REASON,
            mode="CASH",
            actor=self.accounts,
            request_key="delegated-refund-2",
        )
        self.outsider_accounts.can_approve_refunds = True
        self.outsider_accounts.save(update_fields=["can_approve_refunds"])
        with self.assertRaises(PermissionDenied):
            decide_refund(refund_2, approve=True, actor=self.outsider_accounts)
        self.client.force_login(self.outsider_accounts)
        self.assertEqual(
            self.client.post(
                reverse("payments:refund_decide", args=[refund_2.pk]),
                {"decision": "approve"},
            ).status_code,
            404,
        )

    def test_delegated_accounts_reversal_approval_is_centre_and_capability_scoped(self):
        approver_accounts = self._make_accounts("approver_accounts_reversal", self.centre)
        payment = self.record()
        reversal = request_payment_reversal(
            payment,
            reason=REASON,
            actor=self.accounts,
            request_key="delegated-reversal-1",
        )

        # Without flag: blocked
        with self.assertRaises(PermissionDenied):
            decide_payment_reversal(reversal, approve=True, actor=approver_accounts)

        # Self-approval blocked even with flag (maker-checker)
        self.accounts.can_approve_reversals = True
        self.accounts.save(update_fields=["can_approve_reversals"])
        with self.assertRaises(PermissionDenied):
            decide_payment_reversal(reversal, approve=True, actor=self.accounts)

        # Second delegated accounts user on same centre can decide; other queues read-only
        approver_accounts.can_approve_reversals = True
        approver_accounts.save(update_fields=["can_approve_reversals"])

        self.client.force_login(approver_accounts)
        rev_list_resp = self.client.get(reverse("payments:reversal_list"))
        self.assertEqual(rev_list_resp.status_code, 200)
        self.assertTrue(rev_list_resp.context["can_decide"])
        self.assertContains(rev_list_resp, "Submit decision")

        refund_list_resp = self.client.get(reverse("payments:refund_list"))
        self.assertEqual(refund_list_resp.status_code, 200)
        self.assertFalse(refund_list_resp.context["can_decide"])

        due_list_resp = self.client.get(reverse("fees:due_date_request_list"))
        self.assertEqual(due_list_resp.status_code, 200)
        self.assertFalse(due_list_resp.context["can_decide"])

        resp = self.client.post(
            reverse("payments:reversal_decide", args=[reversal.pk]),
            {"decision": "approve", "note": "Approved by delegated accounts."},
        )
        self.assertRedirects(resp, reverse("payments:reversal_list"))
        reversal.refresh_from_db()
        self.assertEqual(reversal.status, PaymentReversal.Status.APPROVED)
        self.assertEqual(reversal.decided_by, approver_accounts)

        # Foreign-centre ACCOUNTS user with flag still blocked
        payment_2 = self.record(amount=Decimal("2000.00"))
        reversal_2 = request_payment_reversal(
            payment_2,
            reason=REASON,
            actor=self.accounts,
            request_key="delegated-reversal-2",
        )
        self.outsider_accounts.can_approve_reversals = True
        self.outsider_accounts.save(update_fields=["can_approve_reversals"])
        with self.assertRaises(PermissionDenied):
            decide_payment_reversal(reversal_2, approve=True, actor=self.outsider_accounts)
        self.client.force_login(self.outsider_accounts)
        self.assertEqual(
            self.client.post(
                reverse("payments:reversal_decide", args=[reversal_2.pk]),
                {"decision": "approve"},
            ).status_code,
            404,
        )
