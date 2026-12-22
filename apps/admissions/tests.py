"""Tests for the two-option enrollment fee plan workflow."""

from decimal import Decimal
from urllib.parse import parse_qs, urlparse

from django.core.exceptions import PermissionDenied
from django.urls import reverse

from apps.admissions.models import Admission
from apps.admissions.services import enroll_admission
from apps.fees.models import FeeInstallment, FeePlan
from apps.fees.selectors import admission_fee_summary, current_fee_plan
from apps.fees.services import assign_fee_structure_to_course
from apps.fees.tests.factories import (
    COURSE_DUE_DATES,
    COURSE_FEE,
    GST_AMOUNT,
    GST_RATE,
    TOTAL_PAYABLE,
    FeeTestBase,
    default_components,
)


def _custom_enroll_post_data(installments=None, **overrides) -> dict:
    if installments is None:
        installments = [
            ("Term 1", "53500.00", "2026-09-01"),
            ("Term 2", "53500.00", "2027-02-01"),
        ]
    data = {
        "fee_option": "custom",
        "course_fee": "100000.00",
        "gst_rate": "18.00",
        "notes": "Tailored installment plan for student",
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


class EnrollmentFeeOptionTests(FeeTestBase):
    def test_anonymous_user_redirected_to_login(self):
        admission = self.make_admission(status=Admission.Status.ENQUIRED)
        url = reverse("admissions:enroll", args=[admission.pk])

        response = self.client.get(url)

        self.assertEqual(response.status_code, 302)
        parsed = urlparse(response.url)
        self.assertEqual(parsed.path, reverse("login"))
        self.assertEqual(parse_qs(parsed.query)["next"], [url])

    def test_get_enroll_with_active_structure_defaults_to_course_plan(self):
        structure = self.make_fee_structure()
        assign_fee_structure_to_course(self.course, structure, actor=self.admin)
        admission = self.make_admission(status=Admission.Status.ENQUIRED)
        self.client.force_login(self.admissions)

        response = self.client.get(reverse("admissions:enroll", args=[admission.pk]))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["selected_option"], "default")
        self.assertTrue(response.context["has_active_course_structure"])
        self.assertContains(response, structure.code)
        self.assertContains(response, "Default")
        self.assertContains(response, "Custom")
        self.assertContains(response, "Add installment")

    def test_get_enroll_without_active_structure_defaults_to_custom(self):
        admission = self.make_admission(status=Admission.Status.ENQUIRED)
        self.client.force_login(self.admissions)

        response = self.client.get(reverse("admissions:enroll", args=[admission.pk]))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["selected_option"], "custom")
        self.assertFalse(response.context["has_active_course_structure"])
        self.assertContains(response, "No active fee plan is assigned")

    def test_post_default_option_enrolls_and_snapshots_course_structure(self):
        structure = self.make_fee_structure(actor=self.management)
        assign_fee_structure_to_course(self.course, structure, actor=self.admin)
        admission = self.make_admission(status=Admission.Status.ENQUIRED)
        self.client.force_login(self.admissions)

        response = self.client.post(
            reverse("admissions:enroll", args=[admission.pk]),
            {"fee_option": "default"},
        )

        self.assertRedirects(response, reverse("admissions:admission_detail", args=[admission.pk]))
        admission.refresh_from_db()
        self.assertEqual(admission.status, Admission.Status.ENROLLED)
        self.assertIsNotNone(admission.student.student_id)
        self.assertEqual(admission.enrolled_by, self.admissions)

        plan = current_fee_plan(admission)
        assert plan is not None
        self.assertEqual(plan.status, FeePlan.Status.APPROVED)
        self.assertEqual(plan.source_structure, structure)
        self.assertEqual(plan.total_payable, TOTAL_PAYABLE)
        self.assertEqual(plan.installments.count(), 6)

    def test_post_default_option_without_active_structure_fails_cleanly(self):
        admission = self.make_admission(status=Admission.Status.ENQUIRED)
        self.client.force_login(self.admissions)

        response = self.client.post(
            reverse("admissions:enroll", args=[admission.pk]),
            {"fee_option": "default"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "does not have an active fee structure")
        admission.refresh_from_db()
        self.assertEqual(admission.status, Admission.Status.ENQUIRED)
        self.assertIsNone(admission.student.student_id)
        self.assertFalse(FeePlan.objects.filter(admission=admission).exists())

    def test_post_custom_option_single_installment_without_course_structure(self):
        admission = self.make_admission(status=Admission.Status.ENQUIRED)
        self.client.force_login(self.admissions)

        payload = _custom_enroll_post_data(
            installments=[("Full Course Fee", "107000.00", "2026-09-01")]
        )
        response = self.client.post(reverse("admissions:enroll", args=[admission.pk]), payload)

        self.assertRedirects(response, reverse("admissions:admission_detail", args=[admission.pk]))
        admission.refresh_from_db()
        self.assertEqual(admission.status, Admission.Status.ENROLLED)
        self.assertIsNotNone(admission.student.student_id)

        plan = current_fee_plan(admission)
        assert plan is not None
        self.assertEqual(plan.status, FeePlan.Status.APPROVED)
        self.assertIsNone(plan.source_structure)
        self.assertEqual(plan.approved_by, self.admissions)
        self.assertIsNotNone(plan.approved_at)
        self.assertEqual(plan.course_fee, Decimal("100000.00"))
        self.assertEqual(plan.gst_rate, Decimal("18.00"))
        self.assertEqual(plan.gst_amount, Decimal("18000.00"))
        self.assertEqual(plan.total_payable, Decimal("118000.00"))
        self.assertEqual(plan.installments.count(), 3)

        summary = admission_fee_summary(admission)
        self.assertEqual(summary.total_billed, Decimal("118000.00"))

    def test_post_custom_option_multiple_installments_with_deleted_row(self):
        admission = self.make_admission(status=Admission.Status.ENQUIRED)
        self.client.force_login(self.management)

        payload = _custom_enroll_post_data(
            installments=[
                ("Semester 1", "53500.00", "2026-09-01"),
                ("Semester 2", "53500.00", "2027-02-01"),
                ("Removed Row", "999.00", "2027-06-01"),
            ]
        )
        payload["installments-2-DELETE"] = "on"

        response = self.client.post(reverse("admissions:enroll", args=[admission.pk]), payload)

        self.assertRedirects(response, reverse("admissions:admission_detail", args=[admission.pk]))
        plan = current_fee_plan(admission)
        assert plan is not None
        self.assertEqual(
            list(
                plan.installments.filter(category=FeeInstallment.Category.COURSE)
                .order_by("sequence")
                .values_list("description", flat=True)
            ),
            ["Semester 1", "Semester 2"],
        )

    def test_post_custom_option_recomputes_gst_ignoring_client_totals(self):
        admission = self.make_admission(status=Admission.Status.ENQUIRED)
        self.client.force_login(self.admin)

        payload = _custom_enroll_post_data(
            installments=[
                ("C1", "40000.00", COURSE_DUE_DATES[0].isoformat()),
                ("C2", "50000.00", COURSE_DUE_DATES[1].isoformat()),
                ("C3", "50000.00", COURSE_DUE_DATES[2].isoformat()),
                ("C4", "46650.00", COURSE_DUE_DATES[3].isoformat()),
            ],
            course_fee=str(COURSE_FEE),
            gst_rate=str(GST_RATE),
            gst_amount="1.00",
            total_payable="1.00",
        )
        response = self.client.post(reverse("admissions:enroll", args=[admission.pk]), payload)

        self.assertRedirects(response, reverse("admissions:admission_detail", args=[admission.pk]))
        plan = current_fee_plan(admission)
        assert plan is not None
        self.assertEqual(plan.gst_amount, GST_AMOUNT)
        self.assertEqual(plan.total_payable, TOTAL_PAYABLE)

    def test_post_custom_option_invalid_sum_rolls_back_atomically(self):
        admission = self.make_admission(status=Admission.Status.ENQUIRED)
        self.client.force_login(self.admissions)

        payload = _custom_enroll_post_data(installments=[("Term 1", "50000.00", "2026-09-01")])
        response = self.client.post(reverse("admissions:enroll", args=[admission.pk]), payload)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["selected_option"], "custom")
        self.assertContains(response, "add up to the plan total")
        admission.refresh_from_db()
        self.assertEqual(admission.status, Admission.Status.ENQUIRED)
        self.assertIsNone(admission.student.student_id)
        self.assertFalse(FeePlan.objects.filter(admission=admission).exists())

    def test_accounts_role_cannot_access_enroll_view_or_service(self):
        structure = self.make_fee_structure()
        assign_fee_structure_to_course(self.course, structure, actor=self.admin)
        admission = self.make_admission(status=Admission.Status.ENQUIRED)

        self.client.force_login(self.accounts)
        get_resp = self.client.get(reverse("admissions:enroll", args=[admission.pk]))
        self.assertRedirects(get_resp, reverse("admissions:admission_detail", args=[admission.pk]))
        post_resp = self.client.post(
            reverse("admissions:enroll", args=[admission.pk]),
            {"fee_option": "default"},
        )
        self.assertRedirects(post_resp, reverse("admissions:admission_detail", args=[admission.pk]))

        with self.assertRaises(PermissionDenied):
            enroll_admission(admission, self.accounts, fee_option="default")
        with self.assertRaises(PermissionDenied):
            enroll_admission(
                admission,
                self.accounts,
                fee_option="custom",
                custom_plan_data={
                    "course_fee": COURSE_FEE,
                    "gst_rate": GST_RATE,
                    "components": default_components(),
                },
            )

        admission.refresh_from_db()
        self.assertEqual(admission.status, Admission.Status.ENQUIRED)
        self.assertFalse(FeePlan.objects.filter(admission=admission).exists())

    def test_cross_centre_enroll_returns_404(self):
        admission = self.make_admission(status=Admission.Status.ENQUIRED)
        self.client.force_login(self.other_admissions)

        self.assertEqual(
            self.client.get(reverse("admissions:enroll", args=[admission.pk])).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(
                reverse("admissions:enroll", args=[admission.pk]),
                {"fee_option": "default"},
            ).status_code,
            404,
        )

    def test_already_enrolled_admission_cannot_be_re_enrolled(self):
        admission = self.make_admission(status=Admission.Status.ENROLLED)
        self.client.force_login(self.admin)

        response = self.client.get(reverse("admissions:enroll", args=[admission.pk]))
        self.assertRedirects(response, reverse("admissions:admission_detail", args=[admission.pk]))

        with self.assertRaisesMessage(ValueError, "Only ENQUIRED admissions"):
            enroll_admission(admission, self.admin, fee_option="default")

    def test_service_rejects_invalid_fee_option(self):
        admission = self.make_admission(status=Admission.Status.ENQUIRED)
        with self.assertRaisesMessage(ValueError, "default course fee plan or a custom fee plan"):
            enroll_admission(admission, self.admin, fee_option="invalid")

    def test_admission_detail_shows_source_labels_and_no_create_fee_plan_link(self):
        structure = self.make_fee_structure(code="DEF-2026")
        assign_fee_structure_to_course(self.course, structure, actor=self.admin)

        default_adm = self.make_admission(status=Admission.Status.ENQUIRED)
        enroll_admission(default_adm, self.admissions, fee_option="default")

        custom_adm = self.make_admission(status=Admission.Status.ENQUIRED)
        enroll_admission(
            custom_adm,
            self.admissions,
            fee_option="custom",
            custom_plan_data={
                "course_fee": COURSE_FEE,
                "gst_rate": GST_RATE,
                "components": default_components(),
            },
        )

        self.client.force_login(self.admin)
        default_resp = self.client.get(
            reverse("admissions:admission_detail", args=[default_adm.pk])
        )
        self.assertContains(default_resp, "Course Default (DEF-2026)")
        self.assertNotContains(default_resp, "Create fee plan")

        custom_resp = self.client.get(reverse("admissions:admission_detail", args=[custom_adm.pk]))
        self.assertContains(custom_resp, "Custom Student Plan")
        self.assertNotContains(custom_resp, "Create fee plan")
