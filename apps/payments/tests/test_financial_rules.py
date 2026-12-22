"""Comprehensive tests for GIIMS balance-sheet, validation, and control rules."""

from datetime import date, datetime, timedelta
from decimal import Decimal
from io import StringIO

from django.core.exceptions import PermissionDenied
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from apps.admissions.models import Admission
from apps.fees.models import DueDateChangeRequest
from apps.fees.services import (
    apply_due_date_revision,
    decide_due_date_change,
    request_due_date_change,
    validate_components,
)
from apps.fees.tests.factories import TOTAL_PAYABLE, default_components, make_user
from apps.payments.models import AdvanceCredit, Payment, PaymentMode, PaymentReversal, Refund
from apps.payments.reconciliation import check_admission_integrity, run_financial_integrity_audit
from apps.payments.selectors import (
    available_refundable_credit,
    requestable_direct_refund_amount,
)
from apps.payments.services import (
    apply_advance_credit,
    decide_payment_reversal,
    decide_refund,
    record_payment,
    request_direct_refund,
    request_payment_reversal,
    request_refund,
)
from apps.payments.tests.factories import PaymentTestBase
from apps.reports.selectors import (
    build_collection_report,
    build_due_date_reminders,
    build_outstanding_report,
    build_overdue_installments_report,
    build_student_ledger,
    dashboard_summary,
)

REASON = "Documented financial control test reason."


class FinancialSafetyRulesTests(PaymentTestBase):
    def setUp(self):
        super().setUp()
        self.plan = self.make_approved_plan()
        self.admission = self.plan.admission
        self.installments = list(self.plan.installments.order_by("sequence"))
        self.today = timezone.localdate()

    # -- 1. Payment date, reference & duplicate UTR rules ------------------
    def test_payment_date_rejects_future_pre_admission_and_accounts_backdate_limit(self):
        with self.assertRaisesMessage(ValueError, "future"):
            record_payment(
                self.admission,
                amount=Decimal("1000.00"),
                paid_on=self.today + timedelta(days=1),
                mode=PaymentMode.CASH,
                collection_centre=self.centre,
                actor=self.accounts,
            )

        with self.assertRaisesMessage(ValueError, "earlier than the admission date"):
            record_payment(
                self.admission,
                amount=Decimal("1000.00"),
                paid_on=self.today - timedelta(days=1),
                mode=PaymentMode.CASH,
                collection_centre=self.centre,
                actor=self.admin,
            )

        # Backdate admission creation by 60 days
        Admission.objects.filter(pk=self.admission.pk).update(
            enquired_at=timezone.now() - timedelta(days=60)
        )
        self.admission.refresh_from_db()
        old_date = self.today - timedelta(days=45)

        with self.assertRaisesMessage(ValueError, "30 days"):
            record_payment(
                self.admission,
                amount=Decimal("1000.00"),
                paid_on=old_date,
                mode=PaymentMode.CASH,
                collection_centre=self.centre,
                actor=self.accounts,
            )

        # Management/Admin can backdate beyond 30 days while period is open
        payment = record_payment(
            self.admission,
            amount=Decimal("1000.00"),
            paid_on=old_date,
            mode=PaymentMode.CASH,
            collection_centre=self.centre,
            actor=self.management,
        )
        self.assertEqual(payment.paid_on, old_date)

    @override_settings(GIIMS_ACCOUNTS_BACKDATE_DAYS=7)
    def test_accounts_backdate_setting_is_respected(self):
        Admission.objects.filter(pk=self.admission.pk).update(
            enquired_at=timezone.now() - timedelta(days=30)
        )
        self.admission.refresh_from_db()
        with self.assertRaisesMessage(ValueError, "7 days"):
            record_payment(
                self.admission,
                amount=Decimal("1000.00"),
                paid_on=self.today - timedelta(days=10),
                mode=PaymentMode.CASH,
                collection_centre=self.centre,
                actor=self.accounts,
            )

    def test_non_cash_reference_required_and_duplicate_utr_blocked_until_reversed(self):
        with self.assertRaisesMessage(ValueError, "reference is required"):
            record_payment(
                self.admission,
                amount=Decimal("1000.00"),
                paid_on=self.today,
                mode=PaymentMode.UPI,
                reference="   ",
                collection_centre=self.centre,
                actor=self.accounts,
            )

        first = record_payment(
            self.admission,
            amount=Decimal("1000.00"),
            paid_on=self.today,
            mode=PaymentMode.UPI,
            reference="UTR-DUP-123",
            collection_centre=self.centre,
            actor=self.accounts,
        )

        # Case-insensitive duplicate blocked on POSTED payment
        with self.assertRaisesMessage(ValueError, "already exists"):
            record_payment(
                self.admission,
                amount=Decimal("1000.00"),
                paid_on=self.today,
                mode=PaymentMode.UPI,
                reference="utr-dup-123",
                collection_centre=self.centre,
                actor=self.accounts,
            )

        # Once reversed, the same reference may be re-entered cleanly
        reversal = request_payment_reversal(
            first, reason=REASON, actor=self.accounts, request_key="rev-dup-utr"
        )
        decide_payment_reversal(reversal, approve=True, actor=self.admin)

        reentered = record_payment(
            self.admission,
            amount=Decimal("1000.00"),
            paid_on=self.today,
            mode=PaymentMode.UPI,
            reference="UTR-DUP-123",
            collection_centre=self.centre,
            actor=self.accounts,
        )
        self.assertEqual(reentered.status, Payment.Status.POSTED)

    # -- 2. Refund reservation, credit priority, voucher & date bounds -----
    def test_pending_refunds_reserve_capacity_and_direct_requires_zero_credit(self):
        payment = self.make_payment(admission=self.admission, amount=Decimal("207650.00"))
        lot = self.credit_lot(payment)
        self.assertEqual(lot.remaining_amount, Decimal("10000.00"))

        # Direct refund blocked while active advance credit sits on the admission
        self.assertEqual(requestable_direct_refund_amount(self.admission), Decimal("0.00"))
        with self.assertRaisesMessage(ValueError, "active advance credit"):
            request_direct_refund(
                self.admission,
                amount=Decimal("1000.00"),
                reason=REASON,
                mode=PaymentMode.CASH,
                actor=self.accounts,
                request_key="dir-blocked-by-credit",
            )

        # First pending credit refund reserves 7,000 -> only 3,000 left
        r1 = request_refund(
            lot,
            amount=Decimal("7000.00"),
            reason=REASON,
            mode=PaymentMode.CASH,
            actor=self.accounts,
            request_key="lot-res-1",
        )
        self.assertEqual(available_refundable_credit(lot), Decimal("3000.00"))
        with self.assertRaisesMessage(ValueError, "pending refund requests"):
            request_refund(
                lot,
                amount=Decimal("4000.00"),
                reason=REASON,
                mode=PaymentMode.CASH,
                actor=self.accounts,
                request_key="lot-res-2",
            )

        # Approving full 10,000 empties credit -> direct refund becomes allowed
        r2 = request_refund(
            lot,
            amount=Decimal("3000.00"),
            reason=REASON,
            mode=PaymentMode.CASH,
            actor=self.accounts,
            request_key="lot-res-3",
        )
        r1 = decide_refund(r1, approve=True, actor=self.admin)
        r2 = decide_refund(r2, approve=True, actor=self.admin)
        self.assertTrue(r1.voucher_number.endswith("/RF/000001"))
        self.assertTrue(r2.voucher_number.endswith("/RF/000002"))

        direct = request_direct_refund(
            self.admission,
            amount=Decimal("5000.00"),
            reason=REASON,
            mode=PaymentMode.BANK_TRANSFER,
            actor=self.accounts,
            request_key="dir-after-credit-cleared",
        )
        # Non-cash refund approval requires payout reference
        with self.assertRaisesMessage(ValueError, "reference is required"):
            decide_refund(direct, approve=True, actor=self.admin, reference="")

        # Refund date before payment date or in future rejected
        with self.assertRaisesMessage(ValueError, "original payment date"):
            decide_refund(
                direct,
                approve=True,
                actor=self.admin,
                refunded_on=self.today - timedelta(days=2),
                reference="UTR-REF-EARLY",
            )
        with self.assertRaisesMessage(ValueError, "future"):
            decide_refund(
                direct,
                approve=True,
                actor=self.admin,
                refunded_on=self.today + timedelta(days=1),
                reference="UTR-REF-FUT",
            )

        decide_refund(
            direct,
            approve=True,
            actor=self.admin,
            refunded_on=self.today,
            reference="UTR-REF-OK-01",
        )
        direct.refresh_from_db()
        self.assertTrue(direct.voucher_number.endswith("/RF/000003"))
        self.assertEqual(direct.reference, "UTR-REF-OK-01")

    # -- 4. Maker-Checker separation of duties -----------------------------
    def test_maker_checker_blocks_self_approval_except_superuser(self):
        other_mgmt = make_user("mgmt_checker", role="MANAGEMENT")
        self.make_payment(admission=self.admission, amount=Decimal("11000.00"))

        # Management cannot self-approve a direct refund
        refund = request_direct_refund(
            self.admission,
            amount=Decimal("2000.00"),
            reason=REASON,
            mode=PaymentMode.CASH,
            actor=self.management,
            request_key="mc-refund",
        )
        with self.assertRaises(PermissionDenied):
            decide_refund(refund, approve=True, actor=self.management)
        refund = decide_refund(refund, approve=True, actor=other_mgmt)
        self.assertEqual(refund.status, Refund.Status.APPROVED)

        # Management cannot self-approve a reversal (use a separate payment whose balance
        # is not relied upon by the approved direct refund)
        p2 = self.make_payment(admission=self.admission, amount=Decimal("3000.00"))
        rev = request_payment_reversal(
            p2, reason=REASON, actor=self.management, request_key="mc-reversal"
        )
        with self.assertRaises(PermissionDenied):
            decide_payment_reversal(rev, approve=False, actor=self.management)
        rev = decide_payment_reversal(rev, approve=False, actor=other_mgmt)
        self.assertEqual(rev.status, PaymentReversal.Status.REJECTED)

        # Management cannot self-approve a due-date request; superuser can override
        inst = self.course_installments(self.plan)[0]
        due_req = request_due_date_change(
            inst,
            proposed_due_date=inst.original_due_date + timedelta(days=15),
            reason=REASON,
            actor=self.management,
        )
        with self.assertRaises(PermissionDenied):
            decide_due_date_change(due_req, approve=True, actor=self.management)
        due_req = decide_due_date_change(due_req, approve=True, actor=self.admin)
        self.assertEqual(due_req.status, DueDateChangeRequest.Status.APPROVED)

    # -- 5. Re-validate refund invariants at reversal approval time --------
    def test_reversal_approval_revalidates_refund_approved_after_request(self):
        p1 = self.make_payment(admission=self.admission, amount=Decimal("10000.00"))
        self.make_payment(admission=self.admission, amount=Decimal("5000.00"))

        rev = request_payment_reversal(
            p1, reason=REASON, actor=self.accounts, request_key="rev-race-1"
        )
        # Unlinked direct refund of 12,000 approved AFTER reversal was requested
        refund = request_direct_refund(
            self.admission,
            amount=Decimal("12000.00"),
            reason=REASON,
            mode=PaymentMode.CASH,
            actor=self.accounts,
            request_key="refund-after-rev-req",
        )
        decide_refund(refund, approve=True, actor=self.admin)

        with self.assertRaisesMessage(ValueError, "refunds depend"):
            decide_payment_reversal(rev, approve=True, actor=self.admin)

        p1.refresh_from_db()
        self.assertEqual(p1.status, Payment.Status.POSTED)

    # -- 6. Dropped admissions & report exclusions -------------------------
    def test_dropped_admission_blocks_new_payments_allows_refund_and_excludes_reports(self):
        Admission.objects.filter(pk=self.admission.pk).update(
            enquired_at=timezone.make_aware(datetime(2026, 4, 1, 9, 0))
        )
        self.admission.refresh_from_db()
        self.make_payment(admission=self.admission, amount=Decimal("11000.00"))
        self.admission.status = Admission.Status.DROPPED
        self.admission.save(update_fields=["status"])

        with self.assertRaisesMessage(ValueError, "enrolled admission"):
            self.make_payment(admission=self.admission, amount=Decimal("1000.00"))

        # Refund still allowed for dropped student
        refund = request_direct_refund(
            self.admission,
            amount=Decimal("5000.00"),
            reason="Student dropped out of the course.",
            mode=PaymentMode.CASH,
            actor=self.accounts,
            request_key="dropped-refund-ok",
        )
        refund = decide_refund(refund, approve=True, actor=self.admin)
        self.assertEqual(refund.status, Refund.Status.APPROVED)

        # Excluded from Overdue, Reminders, and default Outstanding
        as_of = date(2026, 12, 22)
        _, overdue_rows, _ = build_overdue_installments_report(self.admin, as_of=as_of)
        self.assertEqual(overdue_rows, [])
        reminders = build_due_date_reminders(self.admin, as_of=as_of, window_days=30)
        self.assertEqual(reminders.rows, [])
        default_out = build_outstanding_report(self.admin, as_of=as_of)
        self.assertEqual(default_out.rows, [])
        with_dropped = build_outstanding_report(self.admin, as_of=as_of, include_dropped=True)
        self.assertEqual(len(with_dropped.rows), 1)

        # Admission detail shows Request refund, hides Record payment
        self.client.force_login(self.accounts)
        detail = self.client.get(reverse("admissions:admission_detail", args=[self.admission.pk]))
        self.assertEqual(detail.status_code, 200)
        self.assertContains(detail, "Request refund")
        self.assertNotContains(detail, "Record payment")

    # -- 7. Net Cash Reporting (Dashboard, Collection Report, Ledger) ------
    def test_net_cash_totals_in_dashboard_collection_report_and_ledger(self):
        self.make_payment(admission=self.admission, amount=Decimal("20000.00"))
        refund = request_direct_refund(
            self.admission,
            amount=Decimal("7500.00"),
            reason=REASON,
            mode=PaymentMode.CASH,
            actor=self.accounts,
            request_key="net-cash-refund",
        )
        decide_refund(refund, approve=True, actor=self.admin)

        col = build_collection_report(self.admin)
        self.assertEqual(col.posted_total, Decimal("20000.00"))
        self.assertEqual(col.approved_refund_total, Decimal("7500.00"))
        self.assertEqual(col.net_collection_total, Decimal("12500.00"))

        dash = dashboard_summary(self.accounts)
        self.assertEqual(dash["month_collection"], Decimal("20000.00"))
        self.assertEqual(dash["month_refund_total"], Decimal("7500.00"))
        self.assertEqual(dash["month_net_collection"], Decimal("12500.00"))

        ledger = build_student_ledger(self.admission, as_of=self.today)
        self.assertEqual(ledger.summary.total_collected, Decimal("20000.00"))
        self.assertEqual(ledger.summary.total_refunded, Decimal("7500.00"))
        self.assertEqual(ledger.summary.net_collected, Decimal("12500.00"))

    # -- 8. Due-date & chronological schedule validations ------------------
    def test_non_chronological_course_due_dates_rejected(self):
        rows = default_components()
        # Make course installment 2 earlier than installment 1
        rows[3]["original_due_date"] = date(2026, 6, 1)
        from apps.fees.services import normalize_components

        with self.assertRaisesMessage(ValueError, "chronological order"):
            validate_components(normalize_components(rows), TOTAL_PAYABLE)

    def test_paid_installment_blocks_due_date_change_and_auto_cancels_pending(self):
        c1 = self.course_installments(self.plan)[0]
        req = request_due_date_change(
            c1,
            proposed_due_date=c1.original_due_date + timedelta(days=20),
            reason=REASON,
            actor=self.admissions,
        )
        # Fully settle application, admission, and course installment 1
        self.make_payment(
            admission=self.admission,
            amount=Decimal("51000.00"),
            allocations=[
                {"installment": self.installments[0], "amount": Decimal("1000.00")},
                {"installment": self.installments[1], "amount": Decimal("10000.00")},
                {"installment": c1, "amount": Decimal("40000.00")},
            ],
        )
        req.refresh_from_db()
        self.assertEqual(req.status, DueDateChangeRequest.Status.CANCELLED)

        with self.assertRaisesMessage(ValueError, "already fully paid"):
            apply_due_date_revision(
                c1,
                revised_due_date=c1.original_due_date + timedelta(days=30),
                reason=REASON,
                actor=self.admin,
            )

    def test_credit_settlement_auto_cancels_pending_due_date_request(self):
        c1 = self.course_installments(self.plan)[0]
        req = request_due_date_change(
            c1,
            proposed_due_date=c1.original_due_date + timedelta(days=20),
            reason=REASON,
            actor=self.admissions,
        )
        self.make_payment(admission=self.admission, amount=Decimal("40000.00"), allocations=[])
        apply_advance_credit(
            c1,
            amount=Decimal("40000.00"),
            actor=self.accounts,
            request_key="credit-settle-c1",
        )
        req.refresh_from_db()
        self.assertEqual(req.status, DueDateChangeRequest.Status.CANCELLED)

    def test_unreasonable_due_date_bounds_rejected(self):
        c1 = self.course_installments(self.plan)[0]
        with self.assertRaisesMessage(ValueError, "Due date must fall between"):
            apply_due_date_revision(
                c1,
                revised_due_date=date(2099, 1, 1),
                reason=REASON,
                actor=self.admin,
            )
        with self.assertRaisesMessage(ValueError, "Due date must fall between"):
            request_due_date_change(
                c1,
                proposed_due_date=date(1999, 1, 1),
                reason=REASON,
                actor=self.admissions,
            )

    # -- 8. Integrity Audit, Command & Rich Reconciliation View ------------
    def test_integrity_audit_command_and_view_permissions(self):
        payment = self.make_payment(admission=self.admission, amount=Decimal("200000.00"))
        lot = self.credit_lot(payment)
        r = request_refund(
            lot,
            amount=Decimal("1000.00"),
            reason=REASON,
            mode=PaymentMode.CASH,
            actor=self.accounts,
            request_key="audit-clean-refund",
        )
        decide_refund(r, approve=True, actor=self.admin)

        # Add a second admission holding unapplied credit while still owing fees
        watchlist_adm = self.make_approved_plan().admission
        self.make_payment(admission=watchlist_adm, amount=Decimal("5000.00"), allocations=[])
        # Add a pending refund so Pending Approval Exposure is non-zero
        request_refund(
            AdvanceCredit.objects.get(admission=watchlist_adm),
            amount=Decimal("1500.00"),
            reason=REASON,
            mode=PaymentMode.CASH,
            actor=self.accounts,
            request_key="audit-pending-exposure",
        )

        self.assertEqual(check_admission_integrity(self.admission), [])
        out = StringIO()
        call_command("check_financial_integrity", stdout=out)
        self.assertIn("books balanced", out.getvalue())

        clean_result = run_financial_integrity_audit(centres=[self.centre, self.other_centre])
        self.assertTrue(clean_result.is_balanced)
        self.assertEqual(clean_result.conservation_variance, Decimal("0.00"))
        self.assertEqual(clean_result.total_accounted_funds, clean_result.total_posted_payments)
        self.assertEqual(len(clean_result.by_centre), 2)
        self.assertEqual(len(clean_result.check_summary), 5)
        self.assertEqual(clean_result.pending_refund_count, 1)
        self.assertEqual(clean_result.pending_refund_total, Decimal("1500.00"))
        self.assertEqual(
            [row.admission_id for row in clean_result.ready_credit_admissions],
            [watchlist_adm.pk],
        )
        self.assertEqual(len(clean_result.sequences), 1)
        self.assertEqual(clean_result.sequences[0].last_receipt_sequence, 2)
        self.assertEqual(clean_result.sequences[0].last_voucher_sequence, 1)

        # Corrupt stored credit balance directly to confirm detector catches it
        AdvanceCredit.objects.filter(pk=lot.pk).update(remaining_amount=Decimal("5.00"))
        result = run_financial_integrity_audit()
        self.assertFalse(result.is_balanced)
        self.assertTrue(any(i.code == "CREDIT_HISTORY_MISMATCH" for i in result.issues))
        with self.assertRaises(CommandError):
            call_command("check_financial_integrity", stdout=StringIO(), stderr=StringIO())

        # Integrity view access: ACCOUNTS/ADMISSIONS denied, ADMIN/MANAGEMENT allowed
        url = reverse("reports:integrity_check")
        self.client.force_login(self.accounts)
        self.assertEqual(self.client.get(url).status_code, 403)
        self.client.force_login(self.admissions)
        self.assertEqual(self.client.get(url).status_code, 403)

        self.client.force_login(self.management)
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "CREDIT_HISTORY_MISMATCH")
        self.assertContains(resp, "Balance-Sheet Conservation")
        self.assertContains(resp, "Invariant Checks Summary")
        self.assertContains(resp, "Per-Centre Reconciliation")
        self.assertContains(resp, "Pending Approval Exposure")
        self.assertContains(resp, "Unapplied Credit Ready to Apply")
        self.assertContains(resp, "Receipt &amp; Refund Voucher Sequences")
        self.assertNotContains(resp, "Save lock")
        self.assertNotContains(resp, "Accounting Period Close Lock")
