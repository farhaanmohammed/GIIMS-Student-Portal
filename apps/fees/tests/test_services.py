from decimal import Decimal

from django.core.exceptions import PermissionDenied
from django.test import SimpleTestCase

from apps.admissions.models import Admission
from apps.fees.models import FeeInstallment, FeePlan
from apps.fees.services import (
    FeeComponent,
    compute_gst_amounts,
    create_custom_fee_plan_for_admission,
    validate_components,
)
from apps.fees.tests.factories import (
    COURSE_FEE,
    GST_AMOUNT,
    GST_RATE,
    TOTAL_PAYABLE,
    FeeTestBase,
    default_components,
)


class GstCalculationTests(SimpleTestCase):
    def test_eighteen_percent_on_taxable_value(self):
        course_fee, rate, gst_amount, total = compute_gst_amounts(
            Decimal("167500.00"), Decimal("18.00")
        )

        self.assertEqual(course_fee, Decimal("167500.00"))
        self.assertEqual(rate, Decimal("18.00"))
        self.assertEqual(gst_amount, Decimal("30150.00"))
        self.assertEqual(total, Decimal("197650.00"))

    def test_rounding_is_half_up_to_two_places(self):
        _, _, gst_amount, total = compute_gst_amounts(Decimal("100.05"), Decimal("18.00"))

        self.assertEqual(gst_amount, Decimal("18.01"))
        self.assertEqual(total, Decimal("118.06"))

    def test_zero_rate_is_allowed_and_produces_no_gst(self):
        _, _, gst_amount, total = compute_gst_amounts(Decimal("1000.00"), Decimal("0.00"))

        self.assertEqual(gst_amount, Decimal("0.00"))
        self.assertEqual(total, Decimal("1000.00"))

    def test_rate_outside_range_is_rejected(self):
        with self.assertRaises(ValueError):
            compute_gst_amounts(Decimal("1000.00"), Decimal("101.00"))
        with self.assertRaises(ValueError):
            compute_gst_amounts(Decimal("1000.00"), Decimal("-0.01"))


class CreateCustomFeePlanTests(FeeTestBase):
    def test_creation_immediately_approves_and_snapshots_gst_and_total(self):
        plan = self.make_approved_plan()

        self.assertEqual(plan.status, FeePlan.Status.APPROVED)
        self.assertIsNone(plan.source_structure)
        self.assertEqual(plan.approved_by, self.admin)
        self.assertIsNotNone(plan.approved_at)
        self.assertEqual(plan.version, 1)
        self.assertEqual(plan.course_fee, COURSE_FEE)
        self.assertEqual(plan.gst_rate, GST_RATE)
        self.assertEqual(plan.gst_amount, GST_AMOUNT)
        self.assertEqual(plan.total_payable, TOTAL_PAYABLE)
        self.assertEqual(plan.currency, "INR")

    def test_creation_builds_six_components_in_order(self):
        plan = self.make_approved_plan()

        installments = list(plan.installments.order_by("sequence"))
        self.assertEqual(len(installments), 6)
        self.assertEqual([row.sequence for row in installments], [1, 2, 3, 4, 5, 6])
        self.assertEqual(
            [row.category for row in installments],
            [
                FeeInstallment.Category.APPLICATION,
                FeeInstallment.Category.ADMISSION,
                FeeInstallment.Category.COURSE,
                FeeInstallment.Category.COURSE,
                FeeInstallment.Category.COURSE,
                FeeInstallment.Category.COURSE,
            ],
        )
        self.assertIsNone(installments[0].original_due_date)
        self.assertIsNone(installments[1].original_due_date)
        for course_row in installments[2:]:
            self.assertIsNotNone(course_row.original_due_date)

    def test_components_sum_to_total_payable(self):
        plan = self.make_approved_plan()

        component_total = sum((row.amount for row in plan.installments.all()), Decimal("0.00"))

        self.assertEqual(component_total, plan.total_payable)
        self.assertEqual(
            component_total,
            Decimal("197650.00"),
            "Application and admission charges must sit inside the total, not on top of it.",
        )

    def test_creation_rejects_non_enrolled_admission(self):
        admission = self.make_admission(status=Admission.Status.ENQUIRED)

        with self.assertRaisesMessage(ValueError, "enrolled admission"):
            self.make_approved_plan(admission=admission)

    def test_creation_rejects_when_approved_plan_already_exists(self):
        admission = self.make_admission()
        self.make_approved_plan(admission=admission)

        with self.assertRaisesMessage(ValueError, "already has an approved fee plan"):
            self.make_approved_plan(admission=admission)

    def test_creation_rejects_when_draft_plan_already_exists(self):
        admission = self.make_admission()
        self.make_plan_row(admission=admission, status=FeePlan.Status.DRAFT)

        with self.assertRaisesMessage(ValueError, "already has a draft fee plan"):
            self.make_approved_plan(admission=admission)

    def test_creation_allows_enrollment_roles_and_rejects_accounts(self):
        for actor in (self.admin, self.management, self.admissions):
            with self.subTest(role=actor.role):
                plan = create_custom_fee_plan_for_admission(
                    self.make_admission(),
                    course_fee=COURSE_FEE,
                    gst_rate=GST_RATE,
                    components=default_components(),
                    actor=actor,
                )
                self.assertEqual(plan.status, FeePlan.Status.APPROVED)
                self.assertEqual(plan.approved_by, actor)

        with self.assertRaises(PermissionDenied):
            create_custom_fee_plan_for_admission(
                self.make_admission(),
                course_fee=COURSE_FEE,
                gst_rate=GST_RATE,
                components=default_components(),
                actor=self.accounts,
            )

    def test_creation_rejects_cross_centre_actor(self):
        admission = self.make_admission(centre=self.centre)

        with self.assertRaises(PermissionDenied):
            create_custom_fee_plan_for_admission(
                admission,
                course_fee=COURSE_FEE,
                gst_rate=GST_RATE,
                components=default_components(),
                actor=self.other_admissions,
            )

    def test_creation_rejects_wrong_component_count(self):
        components = default_components()[:2]

        with self.assertRaisesMessage(ValueError, "at least one course installment"):
            self.make_approved_plan(components=components)

    def test_creation_rejects_duplicate_stage_component(self):
        components = default_components()
        components[1]["category"] = FeeInstallment.Category.APPLICATION
        components[1]["original_due_date"] = None

        with self.assertRaisesMessage(ValueError, "exactly one application"):
            self.make_approved_plan(components=components)

    def test_creation_rejects_component_sum_mismatch(self):
        components = default_components()
        components[0]["amount"] = Decimal("1001.00")

        with self.assertRaisesMessage(ValueError, "add up to the plan total"):
            self.make_approved_plan(components=components)

    def test_creation_rejects_stage_charge_with_date(self):
        components = default_components()
        components[0]["original_due_date"] = components[2]["original_due_date"]

        with self.assertRaisesMessage(ValueError, "stage-based"):
            self.make_approved_plan(components=components)

    def test_creation_rejects_course_installment_without_date(self):
        components = default_components()
        components[2]["original_due_date"] = None

        with self.assertRaisesMessage(ValueError, "suggested due date"):
            self.make_approved_plan(components=components)

    def test_creation_rejects_sequence_gap(self):
        components = default_components()
        components[-1]["sequence"] = 7

        with self.assertRaisesMessage(ValueError, "contiguous"):
            self.make_approved_plan(components=components)

    def test_creation_rejects_non_positive_component_amount(self):
        components = default_components()
        components[0]["amount"] = Decimal("0.00")

        with self.assertRaisesMessage(ValueError, "greater than zero"):
            self.make_approved_plan(components=components)


class ComponentValidationUnitTests(SimpleTestCase):
    def test_stage_components_inside_total_are_accepted(self):
        rows = [FeeComponent(**row) for row in default_components()]

        validate_components(rows, TOTAL_PAYABLE)
