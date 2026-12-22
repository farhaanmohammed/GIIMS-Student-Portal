"""
Fee plan lifecycle and due-date workflow services.

Every function here is atomic, re-validates server-side, and never trusts
client-submitted totals. No service computes or applies a late fee, penalty,
discount, waiver, or concession.
"""

from collections import Counter
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from itertools import pairwise

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Max
from django.utils import timezone

from apps.academics.models import Course
from apps.admissions.models import Admission
from apps.fees.models import (
    FEE_STRUCTURE_CODE_VALIDATOR,
    DueDateChangeRequest,
    FeeInstallment,
    FeePlan,
    FeeStructure,
    FeeStructureComponent,
    InstallmentDueDateRevision,
)
from apps.fees.selectors import effective_due_date

STRUCTURE_MANAGER_ROLES = frozenset({"ADMIN", "MANAGEMENT"})
ENROLLMENT_ROLES = frozenset({"ADMIN", "MANAGEMENT", "ADMISSIONS"})
DUE_DATE_APPLIER_ROLES = frozenset({"ADMIN", "MANAGEMENT"})
MIN_REASON_LENGTH = 10
MONEY_QUANTUM = Decimal("0.01")
GST_RATE_QUANTUM = Decimal("0.01")
PERCENT = Decimal("100")
MIN_COURSE_COMPONENTS = 1
MIN_COMPONENT_COUNT = 3


@dataclass(frozen=True)
class FeeComponent:
    """A single validated component ready to be persisted."""

    sequence: int
    category: str
    description: str
    amount: Decimal
    original_due_date: date | None = None


def _is_authenticated(actor) -> bool:
    return bool(actor is not None and getattr(actor, "is_authenticated", False))


def _has_role(actor, roles: frozenset[str]) -> bool:
    return bool(actor.is_superuser or getattr(actor, "role", None) in roles)


def _require_role(actor, roles: frozenset[str], action: str) -> None:
    if not _is_authenticated(actor):
        raise PermissionDenied("Authentication required.")
    if not _has_role(actor, roles):
        raise PermissionDenied(f"You do not have permission to {action}.")


def _require_due_date_approval(actor, action: str) -> None:
    if not _is_authenticated(actor):
        raise PermissionDenied("Authentication required.")
    if not (
        getattr(actor, "has_due_date_approval_access", False)
        or _has_role(actor, DUE_DATE_APPLIER_ROLES)
    ):
        raise PermissionDenied(f"You do not have permission to {action}.")


def _require_centre_access(actor, admission: Admission) -> None:
    if not _is_authenticated(actor):
        raise PermissionDenied("Authentication required.")
    if not actor.can_access_centre(admission.centre_id):
        raise PermissionDenied("You do not have access to this admission's centre.")


def _money(value) -> Decimal:
    try:
        return Decimal(str(value)).quantize(MONEY_QUANTUM, rounding=ROUND_HALF_UP)
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError("Enter a valid monetary amount.") from exc


def compute_gst_amounts(course_fee, gst_rate) -> tuple[Decimal, Decimal, Decimal, Decimal]:
    """
    Return ``(course_fee, gst_rate, gst_amount, total_payable)``.

    The GST rate is stored per plan. ``gst_amount`` is derived here so a client
    can never submit a total. Rounding is half-up to two decimal places.
    """
    taxable = _money(course_fee)
    rate = _money(gst_rate)
    if taxable < 0:
        raise ValueError("Course fee cannot be negative.")
    if rate < 0 or rate > PERCENT:
        raise ValueError("GST rate must be between 0 and 100.")
    gst_amount = _money(taxable * rate / PERCENT)
    total_payable = _money(taxable + gst_amount)
    return taxable, rate, gst_amount, total_payable


def normalize_components(components) -> list[FeeComponent]:
    """Coerce component mappings or dataclasses into ``FeeComponent`` rows."""
    rows: list[FeeComponent] = []
    for item in components:
        if isinstance(item, FeeComponent):
            rows.append(item)
            continue
        try:
            rows.append(
                FeeComponent(
                    sequence=int(item["sequence"]),
                    category=str(item["category"]),
                    description=str(item.get("description") or "").strip(),
                    amount=_money(item["amount"]),
                    original_due_date=item.get("original_due_date"),
                )
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError("Each fee component needs a sequence, category and amount.") from exc
    return rows


def validate_components(rows: list[FeeComponent], total_payable) -> None:
    """
    Enforce the fee component structure and that components sit inside the total.

    Rules: exactly one application charge, one admission charge, and at least
    one course installment; unique contiguous sequences from 1; positive
    amounts; stage-based charges without a calendar date; course components
    with a suggested date; and the component sum equal to ``total_payable``.
    """
    if len(rows) < MIN_COMPONENT_COUNT:
        raise ValueError(
            "A fee plan needs exactly one application charge, one admission charge, "
            "and at least one course installment."
        )

    valid_categories = {choice for choice, _ in FeeInstallment.Category.choices}
    if any(row.category not in valid_categories for row in rows):
        raise ValueError("Invalid fee component category.")

    counts = Counter(row.category for row in rows)
    if (
        counts[FeeInstallment.Category.APPLICATION] != 1
        or counts[FeeInstallment.Category.ADMISSION] != 1
        or counts[FeeInstallment.Category.COURSE] < MIN_COURSE_COMPONENTS
    ):
        raise ValueError(
            "A fee plan needs exactly one application, one admission, "
            "and at least one course installment."
        )

    if sorted(row.sequence for row in rows) != list(range(1, len(rows) + 1)):
        raise ValueError("Component sequences must be unique and contiguous from 1.")

    for row in rows:
        if not row.description:
            raise ValueError("Every fee component needs a description.")
        if row.amount <= 0:
            raise ValueError("Every fee component amount must be greater than zero.")
        if row.category == "COURSE" and row.original_due_date is None:
            raise ValueError("Every course installment needs a suggested due date.")
        if row.category in {"APPLICATION", "ADMISSION"} and row.original_due_date is not None:
            raise ValueError(
                "Application and admission charges are stage-based and must not have a due date."
            )

    component_total = sum((row.amount for row in rows), Decimal("0.00"))
    if component_total != _money(total_payable):
        raise ValueError(
            "Component amounts must add up to the plan total of "
            f"{_money(total_payable)} (got {component_total})."
        )

    course_rows = sorted(
        (row for row in rows if row.category == FeeInstallment.Category.COURSE),
        key=lambda row: row.sequence,
    )
    for prev, curr in pairwise(course_rows):
        if (
            prev.original_due_date is not None
            and curr.original_due_date is not None
            and curr.original_due_date < prev.original_due_date
        ):
            raise ValueError("Course installment due dates must be in chronological order.")


def _structure_component_rows(structure: FeeStructure) -> list[FeeComponent]:
    return [
        FeeComponent(
            sequence=component.sequence,
            category=component.category,
            description=component.description,
            amount=component.amount,
            original_due_date=component.original_due_date,
        )
        for component in structure.components.all()
    ]


def _create_structure_components(structure: FeeStructure, rows: list[FeeComponent]) -> None:
    FeeStructureComponent.objects.bulk_create(
        [
            FeeStructureComponent(
                fee_structure=structure,
                sequence=row.sequence,
                category=row.category,
                description=row.description,
                amount=row.amount,
                original_due_date=row.original_due_date,
            )
            for row in rows
        ]
    )


def _normalize_structure_code(code) -> str:
    normalized = str(code or "").strip().upper()
    try:
        FEE_STRUCTURE_CODE_VALIDATOR(normalized)
    except ValidationError as exc:
        raise ValueError(exc.messages[0]) from exc
    return normalized


def _normalize_structure_name(name) -> str:
    cleaned = str(name or "").strip()
    if not cleaned:
        raise ValueError("Enter a fee structure name.")
    if len(cleaned) > 150:
        raise ValueError("Fee structure name must be 150 characters or fewer.")
    return cleaned


@transaction.atomic
def create_fee_structure(
    *,
    code: str,
    name: str,
    course_fee,
    gst_rate,
    components,
    actor,
    notes: str = "",
    is_active: bool = True,
) -> FeeStructure:
    """Create a reusable six-component fee structure template."""
    _require_role(actor, STRUCTURE_MANAGER_ROLES, "create fee structures")

    normalized_code = _normalize_structure_code(code)
    cleaned_name = _normalize_structure_name(name)
    if FeeStructure.objects.filter(code=normalized_code).exists():
        raise ValueError(f'A fee structure with code "{normalized_code}" already exists.')

    taxable, rate, gst_amount, total_payable = compute_gst_amounts(course_fee, gst_rate)
    rows = normalize_components(components)
    validate_components(rows, total_payable)

    structure = FeeStructure.objects.create(
        code=normalized_code,
        name=cleaned_name,
        course_fee=taxable,
        gst_rate=rate,
        gst_amount=gst_amount,
        total_payable=total_payable,
        notes=notes or "",
        is_active=bool(is_active),
        created_by=actor,
        updated_by=actor,
    )
    _create_structure_components(structure, rows)
    return structure


@transaction.atomic
def update_fee_structure(
    structure: FeeStructure,
    *,
    code: str | None = None,
    name: str | None = None,
    course_fee=None,
    gst_rate=None,
    components=None,
    notes: str | None = None,
    is_active: bool | None = None,
    actor,
) -> FeeStructure:
    """
    Update a reusable fee structure template.

    Existing student ``FeePlan`` snapshots are independent records and are
    never altered by editing a fee structure.
    """
    _require_role(actor, STRUCTURE_MANAGER_ROLES, "edit fee structures")

    structure = FeeStructure.objects.select_for_update().get(pk=structure.pk)
    normalized_code = structure.code if code is None else _normalize_structure_code(code)
    cleaned_name = structure.name if name is None else _normalize_structure_name(name)
    if FeeStructure.objects.filter(code=normalized_code).exclude(pk=structure.pk).exists():
        raise ValueError(f'A fee structure with code "{normalized_code}" already exists.')

    taxable, rate, gst_amount, total_payable = compute_gst_amounts(
        structure.course_fee if course_fee is None else course_fee,
        structure.gst_rate if gst_rate is None else gst_rate,
    )
    rows = (
        _structure_component_rows(structure)
        if components is None
        else normalize_components(components)
    )
    validate_components(rows, total_payable)

    structure.code = normalized_code
    structure.name = cleaned_name
    structure.course_fee = taxable
    structure.gst_rate = rate
    structure.gst_amount = gst_amount
    structure.total_payable = total_payable
    if notes is not None:
        structure.notes = notes
    if is_active is not None:
        structure.is_active = bool(is_active)
    structure.updated_by = actor
    structure.save(
        update_fields=[
            "code",
            "name",
            "course_fee",
            "gst_rate",
            "gst_amount",
            "total_payable",
            "notes",
            "is_active",
            "updated_by",
            "updated_at",
        ]
    )

    if components is not None:
        structure.components.all().delete()
        _create_structure_components(structure, rows)
    return structure


@transaction.atomic
def toggle_fee_structure_active(structure: FeeStructure, *, actor) -> FeeStructure:
    """Activate or deactivate a fee structure template."""
    _require_role(actor, STRUCTURE_MANAGER_ROLES, "toggle fee structures")

    structure = FeeStructure.objects.select_for_update().get(pk=structure.pk)
    structure.is_active = not structure.is_active
    structure.updated_by = actor
    structure.save(update_fields=["is_active", "updated_by", "updated_at"])
    return structure


@transaction.atomic
def assign_fee_structure_to_course(
    course: Course,
    fee_structure: FeeStructure | None,
    *,
    actor,
) -> Course:
    """
    Assign (or clear) the active fee structure linked to a course.

    Only affects future enrollments; existing enrolled students keep their
    snapshotted ``FeePlan``.
    """
    _require_role(actor, STRUCTURE_MANAGER_ROLES, "assign fee structures to courses")

    course = Course.objects.select_for_update().get(pk=course.pk)
    if fee_structure is not None:
        if not course.is_active:
            raise ValueError("Only an active course can be assigned a fee structure.")
        fee_structure = FeeStructure.objects.get(pk=fee_structure.pk)
        if not fee_structure.is_active:
            raise ValueError("Only an active fee structure can be assigned to a course.")
    course.fee_structure = fee_structure
    course.save(update_fields=["fee_structure", "updated_at"])
    return course


@transaction.atomic
def apply_course_fee_structure_to_admission(
    admission: Admission,
    fee_structure: FeeStructure,
    *,
    actor,
) -> FeePlan:
    """
    Snapshot a course's active ``FeeStructure`` onto an enrolled admission as an
    immediately ``APPROVED`` ``FeePlan`` with six ``FeeInstallment`` rows.
    """
    _require_role(actor, ENROLLMENT_ROLES, "apply a course fee structure on enrollment")

    admission = Admission.objects.select_related("centre").get(pk=admission.pk)
    _require_centre_access(actor, admission)
    if admission.status != Admission.Status.ENROLLED:
        raise ValueError("A fee structure can only be applied to an enrolled admission.")
    if FeePlan.objects.filter(admission=admission, status=FeePlan.Status.APPROVED).exists():
        raise ValueError("This admission already has an approved fee plan.")
    if FeePlan.objects.filter(admission=admission, status=FeePlan.Status.DRAFT).exists():
        raise ValueError("This admission already has a draft fee plan.")

    structure = (
        FeeStructure.objects.select_related("created_by", "updated_by")
        .prefetch_related("components")
        .get(pk=fee_structure.pk)
    )
    if not structure.is_active:
        raise ValueError("Cannot apply an inactive fee structure to an admission.")

    taxable, rate, gst_amount, total_payable = compute_gst_amounts(
        structure.course_fee, structure.gst_rate
    )
    rows = _structure_component_rows(structure)
    validate_components(rows, total_payable)

    approver = structure.updated_by or structure.created_by
    now = timezone.now()
    plan = FeePlan.objects.create(
        admission=admission,
        source_structure=structure,
        version=_next_version(admission),
        status=FeePlan.Status.APPROVED,
        currency=structure.currency,
        course_fee=taxable,
        gst_rate=rate,
        gst_amount=gst_amount,
        total_payable=total_payable,
        notes=structure.notes,
        approved_at=now,
        approved_by=approver,
    )
    _create_installments(plan, rows)
    return plan


@transaction.atomic
def create_custom_fee_plan_for_admission(
    admission: Admission,
    *,
    course_fee,
    gst_rate,
    components,
    actor,
    notes: str = "",
) -> FeePlan:
    """
    Create an immediately ``APPROVED`` custom ``FeePlan`` tailored to a single
    student during enrollment (no ``source_structure``).
    """
    _require_role(actor, ENROLLMENT_ROLES, "create a custom fee plan on enrollment")

    admission = Admission.objects.select_related("centre").get(pk=admission.pk)
    _require_centre_access(actor, admission)
    if admission.status != Admission.Status.ENROLLED:
        raise ValueError("A fee plan can only be created for an enrolled admission.")
    if FeePlan.objects.filter(admission=admission, status=FeePlan.Status.APPROVED).exists():
        raise ValueError("This admission already has an approved fee plan.")
    if FeePlan.objects.filter(admission=admission, status=FeePlan.Status.DRAFT).exists():
        raise ValueError("This admission already has a draft fee plan.")

    taxable, rate, gst_amount, total_payable = compute_gst_amounts(course_fee, gst_rate)
    rows = normalize_components(components)
    validate_components(rows, total_payable)

    plan = FeePlan.objects.create(
        admission=admission,
        source_structure=None,
        version=_next_version(admission),
        status=FeePlan.Status.APPROVED,
        currency="INR",
        course_fee=taxable,
        gst_rate=rate,
        gst_amount=gst_amount,
        total_payable=total_payable,
        notes=notes or "",
        approved_at=timezone.now(),
        approved_by=actor,
    )
    _create_installments(plan, rows)
    return plan


def _create_installments(plan: FeePlan, rows: list[FeeComponent]) -> None:
    FeeInstallment.objects.bulk_create(
        [
            FeeInstallment(
                fee_plan=plan,
                sequence=row.sequence,
                category=row.category,
                description=row.description,
                amount=row.amount,
                original_due_date=row.original_due_date,
            )
            for row in rows
        ]
    )


def _next_version(admission: Admission) -> int:
    highest = FeePlan.objects.filter(admission=admission).aggregate(Max("version"))["version__max"]
    return (highest or 0) + 1


def _validate_reason(reason) -> str:
    cleaned = (reason or "").strip()
    if len(cleaned) < MIN_REASON_LENGTH:
        raise ValueError(f"A reason of at least {MIN_REASON_LENGTH} characters is required.")
    return cleaned


def _require_course_installment_on_approved_plan(installment: FeeInstallment) -> None:
    if installment.fee_plan.status != FeePlan.Status.APPROVED:
        raise ValueError("Due dates can only be revised on an approved fee plan.")
    if installment.category != FeeInstallment.Category.COURSE:
        raise ValueError(
            "Application and admission charges are stage-based and have no due date to revise."
        )


def _require_enrolled_and_unpaid_course_installment(installment: FeeInstallment) -> None:
    _require_course_installment_on_approved_plan(installment)
    if installment.fee_plan.admission.status != Admission.Status.ENROLLED:
        raise ValueError("Due dates can only be changed for an enrolled admission.")
    from apps.payments.selectors import installment_outstanding

    if installment_outstanding(installment) <= Decimal("0.00"):
        raise ValueError(
            "Due date cannot be changed because this installment is already fully paid."
        )


def _validate_due_date_bounds(target_date: date, installment: FeeInstallment) -> None:
    today = timezone.localdate()
    admission = installment.fee_plan.admission
    floor_candidates = [today, admission.academic_year.start_date]
    if admission.enquired_at:
        floor_candidates.append(timezone.localtime(admission.enquired_at).date())
    if installment.original_due_date:
        floor_candidates.append(installment.original_due_date)
    min_date = min(floor_candidates) - timedelta(days=180)

    ceil_candidates = [today, admission.academic_year.end_date]
    if installment.original_due_date:
        ceil_candidates.append(installment.original_due_date)
    max_date = max(ceil_candidates) + timedelta(days=365 * 3)

    if target_date < min_date or target_date > max_date:
        raise ValueError(
            f"Due date must fall between {min_date.isoformat()} and {max_date.isoformat()}."
        )


def _require_not_self_approval(actor, requested_by_id: int | None, label: str) -> None:
    if not actor.is_superuser and requested_by_id is not None and actor.pk == requested_by_id:
        raise PermissionDenied(
            f"You cannot decide a {label} that you submitted yourself. "
            "Another authorised approver must review it."
        )


@transaction.atomic
def request_due_date_change(
    installment: FeeInstallment,
    *,
    proposed_due_date,
    reason,
    actor,
) -> DueDateChangeRequest:
    """
    Raise a pending request. Any centre-authorized role may do this, including
    ``ADMISSIONS`` and ``ACCOUNTS``, which cannot apply the change directly.
    """
    if not _is_authenticated(actor):
        raise PermissionDenied("Authentication required.")

    installment = (
        FeeInstallment.objects.select_for_update()
        .select_related("fee_plan__admission__centre", "fee_plan__admission__academic_year")
        .get(pk=installment.pk)
    )
    _require_centre_access(actor, installment.fee_plan.admission)
    _require_enrolled_and_unpaid_course_installment(installment)
    reason = _validate_reason(reason)
    if proposed_due_date is None:
        raise ValueError("A proposed due date is required.")
    _validate_due_date_bounds(proposed_due_date, installment)
    if installment.due_date_change_requests.filter(
        status=DueDateChangeRequest.Status.PENDING
    ).exists():
        raise ValueError("A pending due-date change request already exists for this installment.")

    current_due_date = effective_due_date(installment)
    if proposed_due_date == current_due_date:
        raise ValueError("The proposed due date matches the current effective due date.")

    return DueDateChangeRequest.objects.create(
        installment=installment,
        requested_by=actor,
        previous_due_date=current_due_date,
        proposed_due_date=proposed_due_date,
        reason=reason,
    )


@transaction.atomic
def decide_due_date_change(
    request: DueDateChangeRequest,
    *,
    approve: bool,
    actor,
    note: str = "",
) -> DueDateChangeRequest:
    """Approve (creating the revision) or reject a pending request."""
    _require_due_date_approval(actor, "decide due-date change requests")

    request = (
        DueDateChangeRequest.objects.select_for_update()
        .select_related(
            "installment__fee_plan__admission__centre",
            "installment__fee_plan__admission__academic_year",
        )
        .get(pk=request.pk)
    )
    _require_centre_access(actor, request.installment.fee_plan.admission)
    if request.status != DueDateChangeRequest.Status.PENDING:
        raise ValueError("Only pending requests can be decided.")
    _require_not_self_approval(actor, request.requested_by_id, "due-date change request")

    installment = request.installment
    if approve:
        _require_enrolled_and_unpaid_course_installment(installment)
        _validate_due_date_bounds(request.proposed_due_date, installment)
        current_due_date = effective_due_date(installment)
        if request.proposed_due_date == current_due_date:
            raise ValueError(
                "The proposed due date matches the current effective due date; nothing to apply."
            )
        InstallmentDueDateRevision.objects.create(
            installment=installment,
            previous_due_date=current_due_date,
            revised_due_date=request.proposed_due_date,
            reason=request.reason,
            revised_by=actor,
            source_request=request,
        )
        request.status = DueDateChangeRequest.Status.APPROVED
    else:
        _require_course_installment_on_approved_plan(installment)
        request.status = DueDateChangeRequest.Status.REJECTED

    request.decided_by = actor
    request.decided_at = timezone.now()
    request.decision_note = (note or "").strip()
    request.save(update_fields=["status", "decided_by", "decided_at", "decision_note"])
    return request


@transaction.atomic
def apply_due_date_revision(
    installment: FeeInstallment,
    *,
    revised_due_date,
    reason,
    actor,
) -> InstallmentDueDateRevision:
    """
    Apply a due-date change directly for ``ADMIN``/``MANAGEMENT`` or users
    granted ``can_approve_due_dates``.

    Earlier and later dates are both allowed. Amounts and the original
    suggested date are never touched.
    """
    _require_due_date_approval(actor, "apply due-date revisions")

    installment = (
        FeeInstallment.objects.select_for_update()
        .select_related("fee_plan__admission__centre", "fee_plan__admission__academic_year")
        .get(pk=installment.pk)
    )
    _require_centre_access(actor, installment.fee_plan.admission)
    _require_enrolled_and_unpaid_course_installment(installment)
    reason = _validate_reason(reason)
    if revised_due_date is None:
        raise ValueError("A revised due date is required.")
    _validate_due_date_bounds(revised_due_date, installment)

    current_due_date = effective_due_date(installment)
    if revised_due_date == current_due_date:
        raise ValueError("The revised due date matches the current effective due date.")

    return InstallmentDueDateRevision.objects.create(
        installment=installment,
        previous_due_date=current_due_date,
        revised_due_date=revised_due_date,
        reason=reason,
        revised_by=actor,
        source_request=None,
    )
