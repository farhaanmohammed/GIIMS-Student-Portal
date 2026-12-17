"""Tests for reusable Course Fee Structures and auto-application on enrollment."""

from datetime import date
from decimal import Decimal
from urllib.parse import parse_qs, urlparse

from django.contrib import admin
from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, transaction
from django.db.models import ProtectedError
from django.test import RequestFactory
from django.urls import reverse

from apps.academics.forms import CourseForm
from apps.admissions.models import Admission
from apps.admissions.services import enroll_admission
from apps.fees.models import (
    FeeInstallment,
    FeePlan,
    FeeStructure,
    FeeStructureComponent,
)
from apps.fees.selectors import admission_fee_summary, current_fee_plan
from apps.fees.services import (
    assign_fee_structure_to_course,
    create_fee_plan_version,
    create_fee_structure,
    toggle_fee_structure_active,
    update_fee_structure,
)
from apps.fees.tests.factories import (
    COURSE_DUE_DATES,
    COURSE_FEE,
    GST_AMOUNT,
    GST_RATE,
    TOTAL_PAYABLE,
    FeeTestBase,
    default_components,
)


def _valid_structure_post_data(installments=None, **overrides) -> dict:
    if installments is None:
        installments = [
            ("Course Installment 1", "40000.00", COURSE_DUE_DATES[0].isoformat()),
            ("Course Installment 2", "50000.00", COURSE_DUE_DATES[1].isoformat()),
            ("Course Installment 3", "50000.00", COURSE_DUE_DATES[2].isoformat()),
            ("Course Installment 4", "46650.00", COURSE_DUE_DATES[3].isoformat()),
        ]
    data = {
        "code": "lscm-2026",
        "name": "Logistics & SCM July 2026",
        "is_active": "on",
        "course_fee": "167500.00",
        "gst_rate": "18.00",
        "notes": "Standard intake structure",
        "application_description": "Application Fee",
        "application_amount": "1000.00",
        "admission_description": "Admission Fee",
        "admission_amount": "10000.00",
        "installments-TOTAL_FORMS": str(len(installments)),
        "installments-INITIAL_FORMS": "0",
        "installments-MIN_NUM_FORMS": "1",
        "installments-MAX_NUM_FORMS": "1000",
    }
    for idx, (desc, amount, due) in enumerate(installments):
        data[f"installments-{idx}-description"] = desc
        data[f"installments-{idx}-amount"] = amount
        data[f"installments-{idx}-due_date"] = due
    data.update(overrides)
    return data


def _alternate_components() -> list[dict]:
    """Taxable 100,000 + 18% GST (18,000) = 118,000 total."""
    return [
        {
            "sequence": 1,
            "category": FeeInstallment.Category.APPLICATION,
            "description": "Application Fee",
            "amount": Decimal("1000.00"),
        },
        {
            "sequence": 2,
            "category": FeeInstallment.Category.ADMISSION,
            "description": "Admission Fee",
            "amount": Decimal("9000.00"),
        },
        {
            "sequence": 3,
            "category": FeeInstallment.Category.COURSE,
            "description": "Term 1",
            "amount": Decimal("27000.00"),
            "original_due_date": date(2026, 8, 1),
        },
        {
            "sequence": 4,
            "category": FeeInstallment.Category.COURSE,
            "description": "Term 2",
            "amount": Decimal("27000.00"),
            "original_due_date": date(2026, 11, 1),
        },
        {
            "sequence": 5,
            "category": FeeInstallment.Category.COURSE,
            "description": "Term 3",
            "amount": Decimal("27000.00"),
            "original_due_date": date(2027, 2, 1),
        },
        {
            "sequence": 6,
            "category": FeeInstallment.Category.COURSE,
            "description": "Term 4",
            "amount": Decimal("27000.00"),
            "original_due_date": date(2027, 5, 1),
        },
    ]


class FeeStructureModelTests(FeeTestBase):
    def test_code_is_normalized_and_unique(self):
        structure = self.make_fee_structure(code="  lsc-01  ")
        self.assertEqual(structure.code, "LSC-01")

        with self.assertRaises(IntegrityError):
            FeeStructure.objects.create(
                code="LSC-01",
                name="Duplicate",
                course_fee=Decimal("0.00"),
                gst_rate=Decimal("0.00"),
                gst_amount=Decimal("0.00"),
                total_payable=Decimal("0.00"),
                created_by=self.admin,
            )

    def test_total_must_match_course_fee_plus_gst_amount(self):
        with self.assertRaises(IntegrityError):
            FeeStructure.objects.create(
                code="BAD-TOTAL",
                name="Bad Total",
                course_fee=Decimal("100.00"),
                gst_rate=Decimal("18.00"),
                gst_amount=Decimal("18.00"),
                total_payable=Decimal("999.00"),
                created_by=self.admin,
            )

    def test_component_due_date_matches_category_constraint(self):
        structure = self.make_fee_structure()
        with self.assertRaises(IntegrityError), transaction.atomic():
            FeeStructureComponent.objects.create(
                fee_structure=structure,
                sequence=7,
                category=FeeInstallment.Category.APPLICATION,
                description="Invalid dated application",
                amount=Decimal("100.00"),
                original_due_date=date(2026, 8, 1),
            )
        with self.assertRaises(IntegrityError), transaction.atomic():
            FeeStructureComponent.objects.create(
                fee_structure=structure,
                sequence=8,
                category=FeeInstallment.Category.COURSE,
                description="Invalid undated course",
                amount=Decimal("100.00"),
                original_due_date=None,
            )

    def test_assigned_structure_cannot_be_deleted_due_to_protect(self):
        structure = self.make_fee_structure()
        assign_fee_structure_to_course(self.course, structure, actor=self.admin)

        with self.assertRaises(ProtectedError):
            structure.delete()


class FeeStructureServiceAndEnrollmentTests(FeeTestBase):
    def test_create_fee_structure_derives_gst_and_creates_six_components(self):
        structure = self.make_fee_structure(code="lsc-jul26")

        self.assertEqual(structure.code, "LSC-JUL26")
        self.assertEqual(structure.course_fee, COURSE_FEE)
        self.assertEqual(structure.gst_rate, GST_RATE)
        self.assertEqual(structure.gst_amount, GST_AMOUNT)
        self.assertEqual(structure.total_payable, TOTAL_PAYABLE)
        self.assertEqual(structure.created_by, self.admin)
        self.assertEqual(structure.components.count(), 6)

    def test_create_fee_structure_rejects_mismatched_component_total(self):
        bad_components = default_components()
        bad_components[-1]["amount"] = Decimal("1.00")

        with self.assertRaisesMessage(ValueError, "must add up to the plan total"):
            create_fee_structure(
                code="BAD-SUM",
                name="Bad Sum",
                course_fee=COURSE_FEE,
                gst_rate=GST_RATE,
                components=bad_components,
                actor=self.admin,
            )
        self.assertFalse(FeeStructure.objects.filter(code="BAD-SUM").exists())

    def test_only_admin_and_management_can_manage_fee_structures(self):
        structure = self.make_fee_structure()
        for role_user in (self.accounts, self.admissions):
            with self.subTest(user=role_user.username):
                with self.assertRaises(PermissionDenied):
                    create_fee_structure(
                        code="DENIED-01",
                        name="Denied",
                        course_fee=COURSE_FEE,
                        gst_rate=GST_RATE,
                        components=default_components(),
                        actor=role_user,
                    )
                with self.assertRaises(PermissionDenied):
                    update_fee_structure(structure, name="Hacked", actor=role_user)
                with self.assertRaises(PermissionDenied):
                    toggle_fee_structure_active(structure, actor=role_user)
                with self.assertRaises(PermissionDenied):
                    assign_fee_structure_to_course(self.course, structure, actor=role_user)

        # Management succeeds
        updated = update_fee_structure(
            structure, name="Updated by Management", actor=self.management
        )
        self.assertEqual(updated.name, "Updated by Management")
        self.assertEqual(updated.updated_by, self.management)

    def test_assign_rejects_inactive_fee_structure(self):
        structure = self.make_fee_structure(is_active=False)

        with self.assertRaisesMessage(ValueError, "Only an active fee structure"):
            assign_fee_structure_to_course(self.course, structure, actor=self.admin)

    def test_enrollment_snapshots_course_fee_structure_into_approved_fee_plan(self):
        structure = self.make_fee_structure(actor=self.management)
        assign_fee_structure_to_course(self.course, structure, actor=self.admin)
        admission = self.make_admission(status=Admission.Status.ENQUIRED)

        # Admissions staff can enroll and automatically snapshot the approved structure.
        enroll_admission(admission, self.admissions)

        admission.refresh_from_db()
        self.assertEqual(admission.status, Admission.Status.ENROLLED)
        self.assertIsNotNone(admission.student.student_id)

        plan = current_fee_plan(admission)
        self.assertIsNotNone(plan)
        assert plan is not None
        self.assertEqual(plan.status, FeePlan.Status.APPROVED)
        self.assertEqual(plan.source_structure, structure)
        self.assertEqual(plan.approved_by, self.management)
        self.assertEqual(plan.course_fee, COURSE_FEE)
        self.assertEqual(plan.gst_rate, GST_RATE)
        self.assertEqual(plan.gst_amount, GST_AMOUNT)
        self.assertEqual(plan.total_payable, TOTAL_PAYABLE)
        self.assertEqual(plan.installments.count(), 6)

        summary = admission_fee_summary(admission)
        self.assertEqual(summary.total_billed, TOTAL_PAYABLE)
        self.assertEqual(summary.total_outstanding, TOTAL_PAYABLE)

    def test_editing_or_switching_course_fee_structure_preserves_existing_students(self):
        structure = self.make_fee_structure(code="V1-2026")
        assign_fee_structure_to_course(self.course, structure, actor=self.admin)

        first_admission = self.make_admission(status=Admission.Status.ENQUIRED)
        enroll_admission(first_admission, self.admissions)
        first_plan = current_fee_plan(first_admission)
        assert first_plan is not None
        first_amounts = list(
            first_plan.installments.order_by("sequence").values_list("amount", flat=True)
        )

        # Edit the structure to a completely different fee schedule.
        update_fee_structure(
            structure,
            course_fee=Decimal("100000.00"),
            gst_rate=Decimal("18.00"),
            components=_alternate_components(),
            actor=self.admin,
        )

        # Existing student's snapshotted FeePlan and installments remain untouched.
        first_plan.refresh_from_db()
        self.assertEqual(first_plan.course_fee, COURSE_FEE)
        self.assertEqual(first_plan.total_payable, TOTAL_PAYABLE)
        self.assertEqual(
            list(first_plan.installments.order_by("sequence").values_list("amount", flat=True)),
            first_amounts,
        )

        # New student enrolling now gets the updated structure.
        second_admission = self.make_admission(status=Admission.Status.ENQUIRED)
        enroll_admission(second_admission, self.admissions)
        second_plan = current_fee_plan(second_admission)
        assert second_plan is not None
        self.assertEqual(second_plan.course_fee, Decimal("100000.00"))
        self.assertEqual(second_plan.total_payable, Decimal("118000.00"))

    def test_enrollment_blocked_when_course_fee_structure_is_deactivated(self):
        structure = self.make_fee_structure()
        assign_fee_structure_to_course(self.course, structure, actor=self.admin)
        toggle_fee_structure_active(structure, actor=self.admin)

        admission = self.make_admission(status=Admission.Status.ENQUIRED)
        with self.assertRaisesMessage(ValueError, "does not have an active fee structure"):
            enroll_admission(admission, self.admin)

        admission.refresh_from_db()
        self.assertEqual(admission.status, Admission.Status.ENQUIRED)
        self.assertIsNone(admission.student.student_id)
        self.assertFalse(FeePlan.objects.filter(admission=admission).exists())

    def test_versioning_auto_applied_plan_preserves_source_structure(self):
        structure = self.make_fee_structure()
        assign_fee_structure_to_course(self.course, structure, actor=self.admin)
        admission = self.make_admission(status=Admission.Status.ENQUIRED)
        enroll_admission(admission, self.admin)

        approved = current_fee_plan(admission)
        assert approved is not None
        draft_v2 = create_fee_plan_version(approved, self.admin)
        self.assertEqual(draft_v2.source_structure, structure)


class FeeStructureViewAndFormTests(FeeTestBase):
    def test_anonymous_users_are_redirected_to_login(self):
        structure = self.make_fee_structure()
        urls = (
            reverse("fees:fee_structure_list"),
            reverse("fees:fee_structure_create"),
            reverse("fees:fee_structure_detail", args=[structure.pk]),
            reverse("fees:fee_structure_update", args=[structure.pk]),
            reverse("fees:fee_structure_toggle", args=[structure.pk]),
            reverse("fees:fee_structure_assign_course", args=[structure.pk]),
        )
        for url in urls:
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 302)
                parsed = urlparse(response.url)
                self.assertEqual(parsed.path, reverse("login"))
                self.assertEqual(parse_qs(parsed.query)["next"], [url])

    def test_role_permissions_for_fee_structure_views(self):
        structure = self.make_fee_structure()
        write_urls = (
            reverse("fees:fee_structure_create"),
            reverse("fees:fee_structure_update", args=[structure.pk]),
            reverse("fees:fee_structure_toggle", args=[structure.pk]),
            reverse("fees:fee_structure_assign_course", args=[structure.pk]),
        )

        # Read-only roles can view list and detail, but get 403 on write routes.
        for user in (self.accounts, self.admissions):
            self.client.force_login(user)
            self.assertEqual(self.client.get(reverse("fees:fee_structure_list")).status_code, 200)
            self.assertEqual(
                self.client.get(
                    reverse("fees:fee_structure_detail", args=[structure.pk])
                ).status_code,
                200,
            )
            for url in write_urls:
                with self.subTest(user=user.username, url=url):
                    self.assertEqual(self.client.get(url).status_code, 403)

        # Management can open create/edit forms and gets 405 on POST-only routes via GET.
        self.client.force_login(self.management)
        self.assertEqual(self.client.get(reverse("fees:fee_structure_create")).status_code, 200)
        self.assertEqual(
            self.client.get(reverse("fees:fee_structure_update", args=[structure.pk])).status_code,
            200,
        )
        self.assertEqual(
            self.client.get(reverse("fees:fee_structure_toggle", args=[structure.pk])).status_code,
            405,
        )
        self.assertEqual(
            self.client.get(
                reverse("fees:fee_structure_assign_course", args=[structure.pk])
            ).status_code,
            405,
        )

    def test_create_edit_toggle_and_assign_workflow_via_views(self):
        self.client.force_login(self.admin)

        # Create
        response = self.client.post(
            reverse("fees:fee_structure_create"),
            _valid_structure_post_data(),
        )
        structure = FeeStructure.objects.get(code="LSCM-2026")
        self.assertRedirects(response, reverse("fees:fee_structure_detail", args=[structure.pk]))
        self.assertEqual(structure.total_payable, TOTAL_PAYABLE)
        self.assertEqual(structure.components.count(), 6)

        # Assign to course from detail view
        assign_response = self.client.post(
            reverse("fees:fee_structure_assign_course", args=[structure.pk]),
            {"course": self.course.pk},
        )
        self.assertRedirects(
            assign_response, reverse("fees:fee_structure_detail", args=[structure.pk])
        )
        self.course.refresh_from_db()
        self.assertEqual(self.course.fee_structure, structure)

        # Edit
        edit_response = self.client.post(
            reverse("fees:fee_structure_update", args=[structure.pk]),
            _valid_structure_post_data(name="Updated Logistics Fee"),
        )
        self.assertRedirects(
            edit_response, reverse("fees:fee_structure_detail", args=[structure.pk])
        )
        structure.refresh_from_db()
        self.assertEqual(structure.name, "Updated Logistics Fee")

        # Toggle inactive
        toggle_response = self.client.post(
            reverse("fees:fee_structure_toggle", args=[structure.pk])
        )
        self.assertRedirects(
            toggle_response, reverse("fees:fee_structure_detail", args=[structure.pk])
        )
        structure.refresh_from_db()
        self.assertFalse(structure.is_active)

    def test_htmx_list_returns_partial_and_filters_apply(self):
        active = self.make_fee_structure(code="ACT-01", name="Active Fee")
        inactive = self.make_fee_structure(code="INA-01", name="Inactive Fee", is_active=False)
        self.client.force_login(self.admin)

        response = self.client.get(
            reverse("fees:fee_structure_list"),
            {"is_active": "1"},
            HTTP_HX_REQUEST="true",
        )
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "fees/partials/_fee_structure_table.html")
        self.assertTemplateNotUsed(response, "base.html")
        self.assertEqual(list(response.context["fee_structures"]), [active])
        self.assertNotContains(response, inactive.code)

    def test_course_form_assigns_active_fee_structure_and_rejects_inactive(self):
        active = self.make_fee_structure(code="ACT-02")
        inactive = self.make_fee_structure(code="INA-02", is_active=False)

        form = CourseForm(
            data={
                "code": "NEW-01",
                "name": "New Course",
                "duration_months": 12,
                "fee_structure": active.pk,
                "description": "",
                "is_active": "on",
            }
        )
        self.assertTrue(form.is_valid(), form.errors)
        course = form.save()
        self.assertEqual(course.fee_structure, active)

        bad_form = CourseForm(
            data={
                "code": "NEW-02",
                "name": "Bad Course",
                "duration_months": 12,
                "fee_structure": inactive.pk,
                "description": "",
                "is_active": "on",
            }
        )
        self.assertFalse(bad_form.is_valid())
        self.assertIn("fee_structure", bad_form.errors)

        # Even when editing a course whose structure was later deactivated,
        # the deactivated structure is no longer offered as an option.
        active.is_active = False
        active.save(update_fields=["is_active"])
        edit_form = CourseForm(instance=course)
        self.assertNotIn(active, list(edit_form.fields["fee_structure"].queryset))

    def test_enroll_view_blocks_missing_structure_and_shows_error_message(self):
        admission = self.make_admission(status=Admission.Status.ENQUIRED)
        self.client.force_login(self.admissions)

        response = self.client.post(
            reverse("admissions:enroll", args=[admission.pk]),
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "does not have an active fee structure")
        admission.refresh_from_db()
        self.assertEqual(admission.status, Admission.Status.ENQUIRED)
        self.assertFalse(FeePlan.objects.filter(admission=admission).exists())

    def test_fee_structure_admin_is_read_only(self):
        request = RequestFactory().get("/admin/fees/")
        request.user = self.admin
        for model in (FeeStructure, FeeStructureComponent):
            model_admin = admin.site._registry[model]
            self.assertFalse(model_admin.has_add_permission(request))
            self.assertFalse(model_admin.has_change_permission(request))
            self.assertFalse(model_admin.has_delete_permission(request))

    def test_create_form_starts_with_one_default_installment_and_supports_single_or_many(self):
        self.client.force_login(self.admin)

        # GET starts with 1 default course installment + Add installment button.
        get_response = self.client.get(reverse("fees:fee_structure_create"))
        self.assertEqual(get_response.status_code, 200)
        self.assertEqual(len(get_response.context["installment_formset"].forms), 1)
        self.assertContains(get_response, "Add installment")
        self.assertContains(get_response, "Course Installment 1")

        # Create a 1-installment structure (taxable 100,000 + 18% GST = 118,000)
        single_payload = _valid_structure_post_data(
            installments=[("Single Course Installment", "107000.00", "2026-09-01")],
            code="SINGLE-01",
            name="Single Installment Structure",
            course_fee="100000.00",
            gst_rate="18.00",
        )
        response = self.client.post(reverse("fees:fee_structure_create"), single_payload)
        structure = FeeStructure.objects.get(code="SINGLE-01")
        self.assertRedirects(response, reverse("fees:fee_structure_detail", args=[structure.pk]))
        self.assertEqual(structure.components.count(), 3)

        # Enrolling a student snapshots the 1-installment structure into an approved plan.
        assign_fee_structure_to_course(self.course, structure, actor=self.admin)
        admission = self.make_admission(status=Admission.Status.ENQUIRED)
        enroll_admission(admission, self.admissions)
        plan = current_fee_plan(admission)
        assert plan is not None
        self.assertEqual(plan.installments.count(), 3)

        # Versioning & opening the edit form for that 1-installment plan works cleanly.
        draft_v2 = create_fee_plan_version(plan, self.admin)
        edit_plan_resp = self.client.get(reverse("fees:fee_plan_update", args=[draft_v2.pk]))
        self.assertEqual(edit_plan_resp.status_code, 200)
        self.assertEqual(edit_plan_resp.context["form"].course_component_count, 1)

        # Updating structure to 2 installments (plus a deleted 3rd row) persists 2 course rows.
        update_payload = _valid_structure_post_data(
            installments=[
                ("Semester 1", "53500.00", "2026-09-01"),
                ("Semester 2", "53500.00", "2027-02-01"),
                ("Removed row", "1000.00", "2027-06-01"),
            ],
            code="SINGLE-01",
            name="Two Installment Structure",
            course_fee="100000.00",
            gst_rate="18.00",
        )
        update_payload["installments-2-DELETE"] = "on"
        update_resp = self.client.post(
            reverse("fees:fee_structure_update", args=[structure.pk]),
            update_payload,
        )
        self.assertRedirects(update_resp, reverse("fees:fee_structure_detail", args=[structure.pk]))
        self.assertEqual(structure.components.count(), 4)
        self.assertEqual(
            list(
                structure.components.filter(category=FeeInstallment.Category.COURSE)
                .order_by("sequence")
                .values_list("description", flat=True)
            ),
            ["Semester 1", "Semester 2"],
        )

    def test_global_back_button_renders_across_pages(self):
        self.client.force_login(self.admin)
        for url in (
            reverse("dashboard"),
            reverse("academics:course_list"),
            reverse("admissions:admission_list"),
            reverse("fees:fee_structure_list"),
            reverse("fees:fee_plan_list"),
        ):
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, 'aria-label="Go back"')
