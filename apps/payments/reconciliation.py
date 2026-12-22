"""
Balance-sheet conservation, reconciliation breakdowns, and financial integrity checks.

Verifies per-admission and global invariants without mutating any data:
1. Allocation conservation:
   Posted Payments == Active Payment Allocations
                    + Active Credit Allocations
                    + Remaining Active Credit
                    + Approved Credit Refund Allocations
2. Credit-lot history match: stored remaining equals derived history.
3. Cash floor: Posted Payments >= Approved Refunds (Net Cash Retained >= 0).
4. No over-allocated installments.
5. Receipt and refund voucher completeness and status consistency.
"""

from dataclasses import dataclass, field
from decimal import Decimal

from django.db.models import Count, Prefetch, Sum

from apps.admissions.models import Admission
from apps.fees.models import DueDateChangeRequest, FeeInstallment, FeePlan
from apps.payments.models import (
    AdvanceCredit,
    InstallmentAllocation,
    Payment,
    PaymentReversal,
    Receipt,
    ReceiptSequence,
    Refund,
    RefundCreditAllocation,
    RefundVoucherSequence,
)
from apps.payments.services import build_receipt_number, build_refund_voucher_number

ZERO = Decimal("0.00")


@dataclass(frozen=True)
class IntegrityIssue:
    """Single discrepancy surfaced by the financial integrity audit."""

    admission_id: int
    student_id: str
    student_name: str
    centre_code: str
    code: str
    message: str


@dataclass(frozen=True)
class CheckStatusRow:
    """Pass/fail status summary for one invariant group."""

    code: str
    label: str
    description: str
    issue_count: int

    @property
    def passed(self) -> bool:
        return self.issue_count == 0


@dataclass(frozen=True)
class CentreReconciliationRow:
    """Per-centre cash and allocation reconciliation summary."""

    centre_code: str
    centre_name: str
    admissions_checked: int
    posted_payments: Decimal
    allocated_to_fees: Decimal
    remaining_credit: Decimal
    approved_credit_refunds: Decimal
    approved_direct_refunds: Decimal
    approved_refunds: Decimal
    net_cash_retained: Decimal
    issue_count: int

    @property
    def is_balanced(self) -> bool:
        return self.issue_count == 0


@dataclass(frozen=True)
class ReadyCreditAdmissionRow:
    """Enrolled admission with both available advance credit and unpaid installments."""

    admission_id: int
    student_id: str
    student_name: str
    centre_code: str
    available_credit: Decimal
    total_outstanding: Decimal


@dataclass(frozen=True)
class SequenceStatusRow:
    """Latest receipt and refund voucher sequence numbers per centre and FY."""

    centre_code: str
    centre_name: str
    financial_year: str
    last_receipt_sequence: int
    last_receipt_number: str
    last_voucher_sequence: int
    last_voucher_number: str


@dataclass(frozen=True)
class _AdmissionMetrics:
    posted_payments: Decimal
    active_payment_allocs: Decimal
    active_credit_allocs: Decimal
    remaining_active_credit: Decimal
    approved_credit_refund_allocs: Decimal
    approved_direct_refunds: Decimal
    approved_refunds: Decimal
    active_credit_lot_count: int
    total_outstanding: Decimal
    issues: list[IntegrityIssue]


@dataclass(frozen=True)
class IntegrityAuditResult:
    """Summary totals, breakdowns, watchlist, and discrepancies for an audit."""

    admissions_checked: int
    total_posted_payments: Decimal
    total_approved_refunds: Decimal
    net_cash_retained: Decimal
    issues: list[IntegrityIssue]
    total_payment_allocations: Decimal = ZERO
    total_credit_allocations: Decimal = ZERO
    total_remaining_credit: Decimal = ZERO
    total_credit_refund_allocations: Decimal = ZERO
    total_direct_refunds: Decimal = ZERO
    total_accounted_funds: Decimal = ZERO
    conservation_variance: Decimal = ZERO
    by_centre: list[CentreReconciliationRow] = field(default_factory=list)
    check_summary: list[CheckStatusRow] = field(default_factory=list)
    ready_credit_admissions: list[ReadyCreditAdmissionRow] = field(default_factory=list)
    pending_refund_count: int = 0
    pending_refund_total: Decimal = ZERO
    pending_reversal_count: int = 0
    pending_reversal_total: Decimal = ZERO
    pending_due_date_count: int = 0
    active_credit_lot_count: int = 0
    sequences: list[SequenceStatusRow] = field(default_factory=list)

    @property
    def is_balanced(self) -> bool:
        return not self.issues


def _issue(admission: Admission, code: str, message: str) -> IntegrityIssue:
    return IntegrityIssue(
        admission_id=admission.pk,
        student_id=admission.student.student_id or "No ID",
        student_name=admission.student.get_full_name(),
        centre_code=admission.centre.code,
        code=code,
        message=message,
    )


def _evaluate_admission(admission: Admission) -> _AdmissionMetrics:
    issues: list[IntegrityIssue] = []

    payments = list(admission.payments.all())
    credit_lots = list(admission.advance_credits.all())
    refunds = list(admission.refunds.all())
    plans = list(admission.fee_plans.all())

    posted_payments = ZERO
    active_payment_allocs = ZERO
    for payment in payments:
        receipt = getattr(payment, "receipt", None)
        if receipt is None:
            issues.append(
                _issue(
                    admission,
                    "MISSING_RECEIPT",
                    f"Payment #{payment.pk} ({payment.amount:.2f}) has no issued receipt.",
                )
            )
        else:
            expected_receipt_status = (
                Receipt.Status.ACTIVE
                if payment.status == Payment.Status.POSTED
                else Receipt.Status.REVERSED
            )
            if receipt.status != expected_receipt_status:
                issues.append(
                    _issue(
                        admission,
                        "RECEIPT_STATUS_MISMATCH",
                        f"Receipt {receipt.number} is {receipt.status}, "
                        f"expected {expected_receipt_status} for {payment.status} payment "
                        f"#{payment.pk}.",
                    )
                )

        if payment.status == Payment.Status.POSTED:
            posted_payments += payment.amount
            for alloc in payment.allocations.all():
                if alloc.status == InstallmentAllocation.Status.ACTIVE:
                    active_payment_allocs += alloc.amount

    remaining_active_credit = ZERO
    active_credit_allocs = ZERO
    approved_credit_refund_allocs = ZERO
    active_credit_lot_count = 0
    for lot in credit_lots:
        lot_active_allocs = sum(
            (
                alloc.amount
                for alloc in lot.allocations.all()
                if alloc.source_type == InstallmentAllocation.Source.ADVANCE_CREDIT
                and alloc.status == InstallmentAllocation.Status.ACTIVE
            ),
            ZERO,
        )
        lot_refund_allocs = sum((ra.amount for ra in lot.refund_allocations.all()), ZERO)
        derived_remaining = (
            ZERO
            if lot.status == AdvanceCredit.Status.REVERSED
            else lot.original_amount - lot_active_allocs - lot_refund_allocs
        )
        if lot.remaining_amount != derived_remaining:
            issues.append(
                _issue(
                    admission,
                    "CREDIT_HISTORY_MISMATCH",
                    f"Credit lot #{lot.pk} remaining is {lot.remaining_amount:.2f}, "
                    f"expected {derived_remaining:.2f} from history.",
                )
            )

        if lot.status == AdvanceCredit.Status.ACTIVE:
            remaining_active_credit += lot.remaining_amount
            if lot.remaining_amount > ZERO:
                active_credit_lot_count += 1
        active_credit_allocs += lot_active_allocs
        approved_credit_refund_allocs += lot_refund_allocs

    approved_refunds = ZERO
    approved_direct_refunds = ZERO
    for refund in refunds:
        if refund.status == Refund.Status.APPROVED:
            approved_refunds += refund.amount
            if refund.source_type == Refund.Source.DIRECT:
                approved_direct_refunds += refund.amount
            if not refund.voucher_number or not refund.refunded_on:
                issues.append(
                    _issue(
                        admission,
                        "REFUND_VOUCHER_MISSING",
                        f"Approved refund #{refund.pk} ({refund.amount:.2f}) is missing "
                        "a voucher number or refund date.",
                    )
                )

    accounted = (
        active_payment_allocs
        + active_credit_allocs
        + remaining_active_credit
        + approved_credit_refund_allocs
    )
    if posted_payments != accounted:
        issues.append(
            _issue(
                admission,
                "ALLOCATION_CONSERVATION_ERROR",
                f"Posted payments ({posted_payments:.2f}) do not equal accounted funds "
                f"({accounted:.2f}): payment allocs={active_payment_allocs:.2f}, "
                f"credit allocs={active_credit_allocs:.2f}, "
                f"remaining credit={remaining_active_credit:.2f}, "
                f"credit refunds={approved_credit_refund_allocs:.2f}.",
            )
        )

    if posted_payments < approved_refunds:
        issues.append(
            _issue(
                admission,
                "NEGATIVE_NET_CASH",
                f"Approved refunds ({approved_refunds:.2f}) exceed posted payments "
                f"({posted_payments:.2f}).",
            )
        )

    total_outstanding = ZERO
    for plan in plans:
        if plan.status not in (FeePlan.Status.APPROVED, FeePlan.Status.SUPERSEDED):
            continue
        for inst in plan.installments.all():
            inst_alloc = sum(
                (
                    alloc.amount
                    for alloc in inst.allocations.all()
                    if alloc.status == InstallmentAllocation.Status.ACTIVE
                ),
                ZERO,
            )
            if inst_alloc > inst.amount:
                issues.append(
                    _issue(
                        admission,
                        "OVER_ALLOCATED_INSTALLMENT",
                        f"Installment #{inst.sequence} ({inst.description}) on plan "
                        f"v{plan.version} has active allocations {inst_alloc:.2f} "
                        f"exceeding billed amount {inst.amount:.2f}.",
                    )
                )
            elif plan.status == FeePlan.Status.APPROVED:
                total_outstanding += inst.amount - inst_alloc

    return _AdmissionMetrics(
        posted_payments=posted_payments,
        active_payment_allocs=active_payment_allocs,
        active_credit_allocs=active_credit_allocs,
        remaining_active_credit=remaining_active_credit,
        approved_credit_refund_allocs=approved_credit_refund_allocs,
        approved_direct_refunds=approved_direct_refunds,
        approved_refunds=approved_refunds,
        active_credit_lot_count=active_credit_lot_count,
        total_outstanding=total_outstanding,
        issues=issues,
    )


def _admission_audit_queryset():
    return Admission.objects.select_related("student", "centre").prefetch_related(
        Prefetch(
            "payments",
            queryset=Payment.objects.select_related("receipt").prefetch_related("allocations"),
        ),
        Prefetch(
            "advance_credits",
            queryset=AdvanceCredit.objects.prefetch_related(
                "allocations",
                Prefetch(
                    "refund_allocations",
                    queryset=RefundCreditAllocation.objects.all(),
                ),
            ),
        ),
        "refunds",
        Prefetch(
            "fee_plans",
            queryset=FeePlan.objects.prefetch_related(
                Prefetch(
                    "installments",
                    queryset=FeeInstallment.objects.prefetch_related("allocations"),
                )
            ),
        ),
    )


def _build_check_summary(issues: list[IntegrityIssue]) -> list[CheckStatusRow]:
    counts: dict[str, int] = {}
    for issue in issues:
        counts[issue.code] = counts.get(issue.code, 0) + 1
    return [
        CheckStatusRow(
            code="ALLOCATION_CONSERVATION",
            label="Allocation Conservation",
            description=(
                "Posted payments equal active payment allocations + credit allocations "
                "+ remaining credit + approved credit refunds."
            ),
            issue_count=counts.get("ALLOCATION_CONSERVATION_ERROR", 0),
        ),
        CheckStatusRow(
            code="CREDIT_HISTORY",
            label="Credit-Lot History Match",
            description=(
                "Stored remaining balance on every advance credit lot matches its "
                "underlying applications and refunds."
            ),
            issue_count=counts.get("CREDIT_HISTORY_MISMATCH", 0),
        ),
        CheckStatusRow(
            code="CASH_FLOOR",
            label="Non-Negative Net Cash Floor",
            description="Approved refunds never exceed posted collections on any admission.",
            issue_count=counts.get("NEGATIVE_NET_CASH", 0),
        ),
        CheckStatusRow(
            code="INSTALLMENT_CAP",
            label="Installment Allocation Cap",
            description="Active allocations never exceed the billed amount on any installment.",
            issue_count=counts.get("OVER_ALLOCATED_INSTALLMENT", 0),
        ),
        CheckStatusRow(
            code="DOCUMENT_COMPLETENESS",
            label="Receipt & Voucher Completeness",
            description=(
                "Every payment has a status-matched receipt and every approved refund "
                "has a voucher number and refund date."
            ),
            issue_count=(
                counts.get("MISSING_RECEIPT", 0)
                + counts.get("RECEIPT_STATUS_MISMATCH", 0)
                + counts.get("REFUND_VOUCHER_MISSING", 0)
            ),
        ),
    ]


def _build_sequences(centres) -> list[SequenceStatusRow]:
    receipt_qs = ReceiptSequence.objects.select_related("centre")
    voucher_qs = RefundVoucherSequence.objects.select_related("centre")
    if centres is not None:
        receipt_qs = receipt_qs.filter(centre__in=centres)
        voucher_qs = voucher_qs.filter(centre__in=centres)

    merged: dict[tuple[str, str], dict] = {}
    for row in receipt_qs:
        key = (row.centre.code, row.financial_year)
        entry = merged.setdefault(
            key,
            {
                "centre_code": row.centre.code,
                "centre_name": row.centre.name,
                "financial_year": row.financial_year,
                "last_receipt_sequence": 0,
                "last_receipt_number": "",
                "last_voucher_sequence": 0,
                "last_voucher_number": "",
            },
        )
        entry["last_receipt_sequence"] = row.last_sequence
        entry["last_receipt_number"] = (
            build_receipt_number(row.centre.code, row.financial_year, row.last_sequence)
            if row.last_sequence > 0
            else ""
        )

    for row in voucher_qs:
        key = (row.centre.code, row.financial_year)
        entry = merged.setdefault(
            key,
            {
                "centre_code": row.centre.code,
                "centre_name": row.centre.name,
                "financial_year": row.financial_year,
                "last_receipt_sequence": 0,
                "last_receipt_number": "",
                "last_voucher_sequence": 0,
                "last_voucher_number": "",
            },
        )
        entry["last_voucher_sequence"] = row.last_sequence
        entry["last_voucher_number"] = (
            build_refund_voucher_number(row.centre.code, row.financial_year, row.last_sequence)
            if row.last_sequence > 0
            else ""
        )

    sorted_items = sorted(
        merged.values(),
        key=lambda item: (item["financial_year"], item["centre_code"]),
    )
    # Sort newest financial year first, then centre code ascending.
    sorted_items.sort(key=lambda item: item["centre_code"])
    sorted_items.sort(key=lambda item: item["financial_year"], reverse=True)
    return [SequenceStatusRow(**item) for item in sorted_items]


def check_admission_integrity(admission: Admission) -> list[IntegrityIssue]:
    """Run all balance-sheet and traceability checks for a single admission."""
    loaded = _admission_audit_queryset().get(pk=admission.pk)
    return _evaluate_admission(loaded).issues


def run_financial_integrity_audit(centres=None) -> IntegrityAuditResult:
    """Audit all admissions (optionally filtered to ``centres``) in bulk."""
    centre_list = list(centres) if centres is not None else None
    qs = _admission_audit_queryset().order_by("centre__code", "pk")
    if centre_list is not None:
        qs = qs.filter(centre__in=centre_list)

    centre_buckets: dict[int, dict] = {}
    if centre_list is not None:
        for centre in centre_list:
            centre_buckets[centre.pk] = {
                "centre_code": centre.code,
                "centre_name": centre.name,
                "admissions_checked": 0,
                "posted_payments": ZERO,
                "allocated_to_fees": ZERO,
                "remaining_credit": ZERO,
                "approved_credit_refunds": ZERO,
                "approved_direct_refunds": ZERO,
                "approved_refunds": ZERO,
                "issue_count": 0,
            }

    admissions_checked = 0
    total_posted = ZERO
    total_payment_allocs = ZERO
    total_credit_allocs = ZERO
    total_remaining_credit = ZERO
    total_credit_refund_allocs = ZERO
    total_direct_refunds = ZERO
    total_refunded = ZERO
    active_credit_lot_count = 0
    issues: list[IntegrityIssue] = []
    ready_credit_admissions: list[ReadyCreditAdmissionRow] = []

    for admission in qs:
        admissions_checked += 1
        metrics = _evaluate_admission(admission)
        total_posted += metrics.posted_payments
        total_payment_allocs += metrics.active_payment_allocs
        total_credit_allocs += metrics.active_credit_allocs
        total_remaining_credit += metrics.remaining_active_credit
        total_credit_refund_allocs += metrics.approved_credit_refund_allocs
        total_direct_refunds += metrics.approved_direct_refunds
        total_refunded += metrics.approved_refunds
        active_credit_lot_count += metrics.active_credit_lot_count
        issues.extend(metrics.issues)

        bucket = centre_buckets.setdefault(
            admission.centre_id,
            {
                "centre_code": admission.centre.code,
                "centre_name": admission.centre.name,
                "admissions_checked": 0,
                "posted_payments": ZERO,
                "allocated_to_fees": ZERO,
                "remaining_credit": ZERO,
                "approved_credit_refunds": ZERO,
                "approved_direct_refunds": ZERO,
                "approved_refunds": ZERO,
                "issue_count": 0,
            },
        )
        bucket["admissions_checked"] += 1
        bucket["posted_payments"] += metrics.posted_payments
        bucket["allocated_to_fees"] += metrics.active_payment_allocs + metrics.active_credit_allocs
        bucket["remaining_credit"] += metrics.remaining_active_credit
        bucket["approved_credit_refunds"] += metrics.approved_credit_refund_allocs
        bucket["approved_direct_refunds"] += metrics.approved_direct_refunds
        bucket["approved_refunds"] += metrics.approved_refunds
        bucket["issue_count"] += len(metrics.issues)

        if (
            admission.status == Admission.Status.ENROLLED
            and metrics.remaining_active_credit > ZERO
            and metrics.total_outstanding > ZERO
        ):
            ready_credit_admissions.append(
                ReadyCreditAdmissionRow(
                    admission_id=admission.pk,
                    student_id=admission.student.student_id or "No ID",
                    student_name=admission.student.get_full_name(),
                    centre_code=admission.centre.code,
                    available_credit=metrics.remaining_active_credit,
                    total_outstanding=metrics.total_outstanding,
                )
            )

    ready_credit_admissions.sort(
        key=lambda row: (-row.available_credit, row.centre_code, row.student_name)
    )

    by_centre = [
        CentreReconciliationRow(
            centre_code=item["centre_code"],
            centre_name=item["centre_name"],
            admissions_checked=item["admissions_checked"],
            posted_payments=item["posted_payments"],
            allocated_to_fees=item["allocated_to_fees"],
            remaining_credit=item["remaining_credit"],
            approved_credit_refunds=item["approved_credit_refunds"],
            approved_direct_refunds=item["approved_direct_refunds"],
            approved_refunds=item["approved_refunds"],
            net_cash_retained=item["posted_payments"] - item["approved_refunds"],
            issue_count=item["issue_count"],
        )
        for item in sorted(centre_buckets.values(), key=lambda c: c["centre_code"])
    ]

    pending_refund_qs = Refund.objects.filter(status=Refund.Status.PENDING)
    pending_reversal_qs = PaymentReversal.objects.filter(status=PaymentReversal.Status.PENDING)
    pending_due_qs = DueDateChangeRequest.objects.filter(
        status=DueDateChangeRequest.Status.PENDING,
        installment__fee_plan__status=FeePlan.Status.APPROVED,
    )
    if centre_list is not None:
        pending_refund_qs = pending_refund_qs.filter(admission__centre__in=centre_list)
        pending_reversal_qs = pending_reversal_qs.filter(payment__admission__centre__in=centre_list)
        pending_due_qs = pending_due_qs.filter(
            installment__fee_plan__admission__centre__in=centre_list
        )

    pending_refund_stats = pending_refund_qs.order_by().aggregate(
        count=Count("pk"),
        total=Sum("amount"),
    )
    pending_reversal_stats = pending_reversal_qs.order_by().aggregate(
        count=Count("pk"),
        total=Sum("amount"),
    )

    total_accounted = (
        total_payment_allocs
        + total_credit_allocs
        + total_remaining_credit
        + total_credit_refund_allocs
    )

    return IntegrityAuditResult(
        admissions_checked=admissions_checked,
        total_posted_payments=total_posted,
        total_approved_refunds=total_refunded,
        net_cash_retained=total_posted - total_refunded,
        issues=issues,
        total_payment_allocations=total_payment_allocs,
        total_credit_allocations=total_credit_allocs,
        total_remaining_credit=total_remaining_credit,
        total_credit_refund_allocations=total_credit_refund_allocs,
        total_direct_refunds=total_direct_refunds,
        total_accounted_funds=total_accounted,
        conservation_variance=total_posted - total_accounted,
        by_centre=by_centre,
        check_summary=_build_check_summary(issues),
        ready_credit_admissions=ready_credit_admissions,
        pending_refund_count=pending_refund_stats["count"] or 0,
        pending_refund_total=pending_refund_stats["total"] or ZERO,
        pending_reversal_count=pending_reversal_stats["count"] or 0,
        pending_reversal_total=pending_reversal_stats["total"] or ZERO,
        pending_due_date_count=pending_due_qs.count(),
        active_credit_lot_count=active_credit_lot_count,
        sequences=_build_sequences(centre_list),
    )
