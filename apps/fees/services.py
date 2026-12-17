"""
Fee plan lifecycle and due-date workflow services.

Every function here is atomic, re-validates server-side, and never trusts
client-submitted totals. No service computes or applies a late fee, penalty,
discount, waiver, or concession.
"""

from collections import Counter
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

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
PLAN_EDITOR_ROLES = frozenset({"ADMIN", "MANAGEMENT", "ACCOUNTS"})
PLAN_APPROVER_ROLES = frozenset({"ADMIN", "MANAGEMENT"})
DUE_DATE_APPLIER_ROLES = frozenset({"ADMIN", "MANAGEMENT", "ACCOUNTS"})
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


def _installment_rows(plan: FeePlan) -> list[FeeComponent]:
    return [
        FeeComponent(
            sequence=installment.sequence,
            category=installment.category,
            description=installment.description,
            amount=installment.amount,
            original_due_date=installment.original_due_date,
        )
        for installment in plan.installments.all()
    ]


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


@transaction.atomic
def create_draft_fee_plan(
    admission: Admission,
    *,
    course_fee,
    gst_rate,
    components,
    actor,
    notes: str = "",
) -> FeePlan:
    """Create a first draft fee plan for an enrolled admission."""
    _require_role(actor, PLAN_EDITOR_ROLES, "create fee plans")

    admission = Admission.objects.select_related("centre").get(pk=admission.pk)
    _require_centre_access(actor, admission)
    if admission.status != Admission.Status.ENROLLED:
        raise ValueError("A fee plan can only be created for an enrolled admission.")
    if FeePlan.objects.filter(admission=admission, status=FeePlan.Status.APPROVED).exists():
        raise ValueError(
            "This admission already has an approved fee plan. Create a new version instead."
        )
    if FeePlan.objects.filter(admission=admission, status=FeePlan.Status.DRAFT).exists():
        raise ValueError("A draft fee plan already exists for this admission.")

    taxable, rate, gst_amount, total_payable = compute_gst_amounts(course_fee, gst_rate)
    rows = normalize_components(components)
    validate_components(rows, total_payable)

    plan = FeePlan.objects.create(
        admission=admission,
        version=_next_version(admission),
        status=FeePlan.Status.DRAFT,
        course_fee=taxable,
        gst_rate=rate,
        gst_amount=gst_amount,
        total_payable=total_payable,
        notes=notes or "",
    )
    _create_installments(plan, rows)
    return plan


@transaction.atomic
def update_draft_fee_plan(
    plan: FeePlan,
    *,
    course_fee=None,
    gst_rate=None,
    components=None,
    notes: str | None = None,
    actor,
) -> FeePlan:
    """Edit a draft plan. Approved, superseded, and cancelled plans are rejected."""
    _require_role(actor, PLAN_EDITOR_ROLES, "edit fee plans")

    plan = FeePlan.objects.select_for_update().select_related("admission__centre").get(pk=plan.pk)
    _require_centre_access(actor, plan.admission)
    if plan.status != FeePlan.Status.DRAFT:
        raise ValueError("Only draft fee plans can be edited.")

    taxable, rate, gst_amount, total_payable = compute_gst_amounts(
        plan.course_fee if course_fee is None else course_fee,
        plan.gst_rate if gst_rate is None else gst_rate,
    )

    if components is None:
        rows = _installment_rows(plan)
    else:
        has_due_date_history = (
            plan.installments.filter(due_date_revisions__isnull=False).exists()
            or plan.installments.filter(due_date_change_requests__isnull=False).exists()
        )
        if has_due_date_history:
            raise ValueError(
                "Cannot replace components on a plan that already has due-date history."
            )
        rows = normalize_components(components)

    validate_components(rows, total_payable)

    plan.course_fee = taxable
    plan.gst_rate = rate
    plan.gst_amount = gst_amount
    plan.total_payable = total_payable
    if notes is not None:
        plan.notes = notes
    plan.save(
        update_fields=[
            "course_fee",
            "gst_rate",
            "gst_amount",
            "total_payable",
            "notes",
            "updated_at",
        ]
    )

    if components is not None:
        plan.installments.all().delete()
        _create_installments(plan, rows)
    return plan


@transaction.atomic
def approve_fee_plan(plan: FeePlan, actor) -> FeePlan:
    """
    Approve a draft plan and supersede any previously approved version.

    Exactly one approved plan remains per admission. The previous version's
    installments and revision history are left untouched.
    """
    _require_role(actor, PLAN_APPROVER_ROLES, "approve fee plans")

    plan = FeePlan.objects.select_for_update().select_related("admission__centre").get(pk=plan.pk)
    _require_centre_access(actor, plan.admission)
    if plan.status != FeePlan.Status.DRAFT:
        raise ValueError("Only draft fee plans can be approved.")

    validate_components(_installment_rows(plan), plan.total_payable)

    now = timezone.now()
    FeePlan.objects.filter(admission=plan.admission, status=FeePlan.Status.APPROVED).exclude(
        pk=plan.pk
    ).update(status=FeePlan.Status.SUPERSEDED, updated_at=now)

    plan.status = FeePlan.Status.APPROVED
    plan.approved_at = now
    plan.approved_by = actor
    plan.save(update_fields=["status", "approved_at", "approved_by", "updated_at"])
    return plan


@transaction.atomic
def create_fee_plan_version(plan: FeePlan, actor) -> FeePlan:
    """Copy an approved plan into a new draft version without touching the original."""
    _require_role(actor, PLAN_EDITOR_ROLES, "create fee plan versions")

    source = FeePlan.objects.select_for_update().select_related("admission__centre").get(pk=plan.pk)
    _require_centre_access(actor, source.admission)
    if source.status != FeePlan.Status.APPROVED:
        raise ValueError("Only an approved fee plan can be versioned.")
    if FeePlan.objects.filter(admission=source.admission, status=FeePlan.Status.DRAFT).exists():
        raise ValueError("A draft version already exists for this admission.")

    new_plan = FeePlan.objects.create(
        admission=source.admission,
        source_structure=source.source_structure,
        version=_next_version(source.admission),
        status=FeePlan.Status.DRAFT,
        supersedes=source,
        currency=source.currency,
        course_fee=source.course_fee,
        gst_rate=source.gst_rate,
        gst_amount=source.gst_amount,
        total_payable=source.total_payable,
        notes=source.notes,
    )
    _create_installments(new_plan, _installment_rows(source))
    return new_plan


@transaction.atomic
def cancel_draft_fee_plan(plan: FeePlan, actor, reason) -> FeePlan:
    """Abandon a draft plan. Cancelling an approved plan is out of scope."""
    _require_role(actor, PLAN_APPROVER_ROLES, "cancel fee plans")
    reason = _validate_reason(reason)

    plan = FeePlan.objects.select_for_update().select_related("admission__centre").get(pk=plan.pk)
    _require_centre_access(actor, plan.admission)
    if plan.status != FeePlan.Status.DRAFT:
        raise ValueError("Only draft fee plans can be cancelled.")

    cancellation_note = f"Cancelled: {reason}"
    plan.notes = f"{plan.notes}\n\n{cancellation_note}".strip() if plan.notes else cancellation_note
    plan.status = FeePlan.Status.CANCELLED
    plan.save(update_fields=["status", "notes", "updated_at"])
    return plan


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
    ``ADMISSIONS``, which cannot apply the change itself.
    """
    if not _is_authenticated(actor):
        raise PermissionDenied("Authentication required.")

    installment = (
        FeeInstallment.objects.select_for_update()
        .select_related("fee_plan__admission__centre")
        .get(pk=installment.pk)
    )
    _require_centre_access(actor, installment.fee_plan.admission)
    _require_course_installment_on_approved_plan(installment)
    reason = _validate_reason(reason)
    if proposed_due_date is None:
        raise ValueError("A proposed due date is required.")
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
    _require_role(actor, DUE_DATE_APPLIER_ROLES, "decide due-date change requests")

    request = (
        DueDateChangeRequest.objects.select_for_update()
        .select_related("installment__fee_plan__admission__centre")
        .get(pk=request.pk)
    )
    _require_centre_access(actor, request.installment.fee_plan.admission)
    if request.status != DueDateChangeRequest.Status.PENDING:
        raise ValueError("Only pending requests can be decided.")

    installment = request.installment
    _require_course_installment_on_approved_plan(installment)

    if approve:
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
    Apply a due-date change directly for ``ADMIN``/``MANAGEMENT``/``ACCOUNTS``.

    Earlier and later dates are both allowed. Amounts and the original
    suggested date are never touched.
    """
    _require_role(actor, DUE_DATE_APPLIER_ROLES, "apply due-date revisions")

    installment = (
        FeeInstallment.objects.select_for_update()
        .select_related("fee_plan__admission__centre")
        .get(pk=installment.pk)
    )
    _require_centre_access(actor, installment.fee_plan.admission)
    _require_course_installment_on_approved_plan(installment)
    reason = _validate_reason(reason)
    if revised_due_date is None:
        raise ValueError("A revised due date is required.")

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
