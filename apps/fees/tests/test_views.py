from datetime import date

from django.urls import reverse

from apps.academics.models import Batch
from apps.admissions.models import Admission
from apps.admissions.services import enroll_admission
from apps.fees.models import DueDateChangeRequest, FeeInstallment, FeePlan
from apps.fees.selectors import current_fee_plan, effective_due_date
from apps.fees.services import assign_fee_structure_to_course
from apps.fees.tests.factories import FeeTestBase, make_student

REASON = "Documented request to revise the installment target date."


class FeeViewTestBase(FeeTestBase):
    def setUp(self):
        super().setUp()
        self.plan = self.make_approved_plan()
        self.installment = self.course_installments(self.plan)[0]


class FeeAuthenticationTests(FeeViewTestBase):
    def test_anonymous_users_are_redirected_to_login_on_every_fee_route(self):
        routes = [
            reverse("fees:fee_plan_list"),
            reverse("fees:fee_plan_detail", args=[self.plan.pk]),
            reverse("fees:installment_due_date", args=[self.installment.pk]),
            reverse("fees:due_date_request_list"),
        ]

        for url in routes:
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 302)
                self.assertIn(reverse("login"), response.url)


class RemovedFeeRoutesTests(FeeViewTestBase):
    def test_removed_fee_plan_and_reassignment_routes_return_404(self):
        self.client.force_login(self.admin)
        removed_paths = [
            "/fees/plans/new/",
            f"/fees/plans/{self.plan.pk}/edit/",
            f"/fees/plans/{self.plan.pk}/approve/",
            f"/fees/plans/{self.plan.pk}/new-version/",
            f"/fees/plans/{self.plan.pk}/cancel/",
            "/fees/reassignments/",
            "/fees/reassignments/request/",
            "/fees/reassignments/1/decide/",
        ]

        for path in removed_paths:
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code, 404)
                self.assertEqual(self.client.post(path).status_code, 404)


class FeePlanListTests(FeeViewTestBase):
    def test_list_is_centre_scoped(self):
        other_batch = Batch.objects.create(
            centre=self.other_centre,
            course=self.course,
            academic_year=self.academic_year,
            code="OCT26",
            start_date=self.batch.start_date,
            end_date=self.batch.end_date,
            is_active=True,
        )
        other_admission = self.make_admission(
            centre=self.other_centre,
            batch=other_batch,
            student=make_student(first_name="Other", last_name="Person"),
        )
        other_plan = self.make_approved_plan(admission=other_admission)

        self.client.force_login(self.accounts)
        response = self.client.get(reverse("fees:fee_plan_list"))

        self.assertContains(response, self.plan.admission.student.get_full_name())
        self.assertNotContains(response, other_plan.admission.student.get_full_name())

    def test_list_filters_by_status(self):
        draft = self.make_plan_row(status=FeePlan.Status.DRAFT)
        self.client.force_login(self.admin)

        response = self.client.get(reverse("fees:fee_plan_list"), {"status": "DRAFT"})

        self.assertEqual(list(response.context["fee_plans"]), [draft])

    def test_list_filters_by_source_course_and_custom(self):
        structure = self.make_fee_structure(code="DEF-LIST")
        assign_fee_structure_to_course(self.course, structure, actor=self.admin)
        course_adm = self.make_admission(status=Admission.Status.ENQUIRED)
        enroll_admission(course_adm, self.admissions, fee_option="default")
        course_plan = current_fee_plan(course_adm)
        assert course_plan is not None

        self.client.force_login(self.admin)

        course_resp = self.client.get(reverse("fees:fee_plan_list"), {"source": "course"})
        self.assertEqual(list(course_resp.context["fee_plans"]), [course_plan])
        self.assertContains(course_resp, "Course: DEF-LIST")

        custom_resp = self.client.get(reverse("fees:fee_plan_list"), {"source": "custom"})
        self.assertEqual(list(custom_resp.context["fee_plans"]), [self.plan])
        self.assertContains(custom_resp, "Custom")

    def test_htmx_request_returns_the_partial_template(self):
        self.client.force_login(self.admin)

        response = self.client.get(reverse("fees:fee_plan_list"), headers={"HX-Request": "true"})

        self.assertTemplateUsed(response, "fees/partials/_fee_plan_table.html")


class FeePlanDetailTests(FeeViewTestBase):
    def test_detail_shows_gst_snapshot_custom_badge_and_no_version_actions(self):
        self.client.force_login(self.accounts)

        response = self.client.get(reverse("fees:fee_plan_detail", args=[self.plan.pk]))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "167500.00")
        self.assertContains(response, "18.00")
        self.assertContains(response, "30150.00")
        self.assertContains(response, "197650.00")
        self.assertContains(response, "Stage-based")
        self.assertContains(response, "Custom Student Plan")
        self.assertNotContains(response, "Version history")
        self.assertNotContains(response, "Create new version")
        self.assertNotContains(response, "Reassign fee structure")

    def test_detail_shows_course_structure_link_for_default_plan(self):
        structure = self.make_fee_structure(code="DEF-DTL")
        assign_fee_structure_to_course(self.course, structure, actor=self.admin)
        admission = self.make_admission(status=Admission.Status.ENQUIRED)
        enroll_admission(admission, self.admissions, fee_option="default")
        plan = current_fee_plan(admission)
        assert plan is not None

        self.client.force_login(self.accounts)
        response = self.client.get(reverse("fees:fee_plan_detail", args=[plan.pk]))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "From course fee structure:")
        self.assertContains(response, "DEF-DTL")

    def test_cross_centre_detail_returns_404(self):
        self.client.force_login(self.other_admissions)

        response = self.client.get(reverse("fees:fee_plan_detail", args=[self.plan.pk]))

        self.assertEqual(response.status_code, 404)


class InstallmentDueDateViewTests(FeeViewTestBase):
    def test_admissions_role_sees_the_request_mode(self):
        self.client.force_login(self.admissions)
        response = self.client.get(reverse("fees:installment_due_date", args=[self.installment.pk]))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Submit request")

    def test_accounts_role_sees_the_request_mode(self):
        self.client.force_login(self.accounts)
        response = self.client.get(reverse("fees:installment_due_date", args=[self.installment.pk]))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Submit request")

    def test_management_role_sees_the_apply_mode(self):
        self.client.force_login(self.management)
        response = self.client.get(reverse("fees:installment_due_date", args=[self.installment.pk]))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Apply revision")

    def test_admissions_post_creates_a_pending_request(self):
        self.client.force_login(self.admissions)

        response = self.client.post(
            reverse("fees:installment_due_date", args=[self.installment.pk]),
            {"proposed_due_date": "2026-08-15", "reason": REASON},
        )

        change_request = DueDateChangeRequest.objects.get(installment=self.installment)
        self.assertRedirects(response, reverse("fees:fee_plan_detail", args=[self.plan.pk]))
        self.assertEqual(change_request.status, DueDateChangeRequest.Status.PENDING)
        self.assertFalse(self.installment.due_date_revisions.exists())

    def test_accounts_post_creates_a_pending_request(self):
        self.client.force_login(self.accounts)

        response = self.client.post(
            reverse("fees:installment_due_date", args=[self.installment.pk]),
            {"proposed_due_date": "2026-08-15", "reason": REASON},
        )

        change_request = DueDateChangeRequest.objects.get(installment=self.installment)
        self.assertRedirects(response, reverse("fees:fee_plan_detail", args=[self.plan.pk]))
        self.assertEqual(change_request.status, DueDateChangeRequest.Status.PENDING)
        self.assertEqual(change_request.requested_by, self.accounts)
        self.assertFalse(self.installment.due_date_revisions.exists())

    def test_accounts_with_flag_sees_apply_mode_and_applies_immediately(self):
        self.accounts.can_approve_due_dates = True
        self.accounts.save(update_fields=["can_approve_due_dates"])
        self.client.force_login(self.accounts)

        get_resp = self.client.get(reverse("fees:installment_due_date", args=[self.installment.pk]))
        self.assertEqual(get_resp.status_code, 200)
        self.assertContains(get_resp, "Apply revision")

        post_resp = self.client.post(
            reverse("fees:installment_due_date", args=[self.installment.pk]),
            {"proposed_due_date": "2026-08-20", "reason": REASON},
        )
        self.assertRedirects(post_resp, reverse("fees:fee_plan_detail", args=[self.plan.pk]))
        self.assertEqual(effective_due_date(self.installment), date(2026, 8, 20))

    def test_management_post_applies_the_revision_immediately(self):
        self.client.force_login(self.management)

        response = self.client.post(
            reverse("fees:installment_due_date", args=[self.installment.pk]),
            {"proposed_due_date": "2026-08-15", "reason": REASON},
        )

        self.assertRedirects(response, reverse("fees:fee_plan_detail", args=[self.plan.pk]))
        self.assertEqual(effective_due_date(self.installment), date(2026, 8, 15))
        self.assertFalse(DueDateChangeRequest.objects.filter(installment=self.installment).exists())

    def test_short_reason_is_rejected_by_the_form(self):
        self.client.force_login(self.admissions)

        response = self.client.post(
            reverse("fees:installment_due_date", args=[self.installment.pk]),
            {"proposed_due_date": "2026-08-15", "reason": "short"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(DueDateChangeRequest.objects.filter(installment=self.installment).exists())

    def test_stage_based_charge_redirects_without_creating_a_request(self):
        application = self.plan.installments.get(category=FeeInstallment.Category.APPLICATION)
        self.client.force_login(self.admissions)

        response = self.client.get(reverse("fees:installment_due_date", args=[application.pk]))

        self.assertRedirects(response, reverse("fees:fee_plan_detail", args=[self.plan.pk]))
        self.assertFalse(DueDateChangeRequest.objects.filter(installment=application).exists())

    def test_cross_centre_installment_returns_404(self):
        self.client.force_login(self.other_admissions)

        response = self.client.get(reverse("fees:installment_due_date", args=[self.installment.pk]))

        self.assertEqual(response.status_code, 404)


class DueDateRequestQueueViewTests(FeeViewTestBase):
    def setUp(self):
        super().setUp()
        self.change_request = DueDateChangeRequest.objects.create(
            installment=self.installment,
            requested_by=self.admissions,
            previous_due_date=self.installment.original_due_date,
            proposed_due_date=date(2026, 8, 15),
            reason=REASON,
        )

    def test_admissions_cannot_open_queue_and_accounts_is_read_only(self):
        self.client.force_login(self.admissions)
        self.assertEqual(self.client.get(reverse("fees:due_date_request_list")).status_code, 403)

        self.client.force_login(self.accounts)
        response = self.client.get(reverse("fees:due_date_request_list"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.installment.description)
        self.assertContains(response, "Awaiting approval")
        self.assertNotContains(
            response, reverse("fees:due_date_request_decide", args=[self.change_request.pk])
        )

    def test_approver_queue_lists_pending_requests(self):
        self.client.force_login(self.management)

        response = self.client.get(reverse("fees:due_date_request_list"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.installment.description)
        self.assertContains(response, "Approve")

    def test_decide_requires_post(self):
        self.client.force_login(self.management)

        response = self.client.get(
            reverse("fees:due_date_request_decide", args=[self.change_request.pk])
        )

        self.assertEqual(response.status_code, 405)

    def test_approve_creates_the_revision(self):
        self.client.force_login(self.management)

        response = self.client.post(
            reverse("fees:due_date_request_decide", args=[self.change_request.pk]),
            {"decision": "approve", "note": "Approved."},
        )

        self.change_request.refresh_from_db()
        self.assertRedirects(response, reverse("fees:due_date_request_list"))
        self.assertEqual(self.change_request.status, DueDateChangeRequest.Status.APPROVED)
        self.assertEqual(effective_due_date(self.installment), date(2026, 8, 15))

    def test_reject_creates_no_revision(self):
        self.client.force_login(self.admin)

        self.client.post(
            reverse("fees:due_date_request_decide", args=[self.change_request.pk]),
            {"decision": "reject", "note": "Not justified."},
        )

        self.change_request.refresh_from_db()
        self.assertEqual(self.change_request.status, DueDateChangeRequest.Status.REJECTED)
        self.assertFalse(self.installment.due_date_revisions.exists())

    def test_admissions_and_accounts_cannot_decide(self):
        for actor in (self.admissions, self.accounts):
            with self.subTest(role=actor.role):
                self.client.force_login(actor)
                response = self.client.post(
                    reverse("fees:due_date_request_decide", args=[self.change_request.pk]),
                    {"decision": "approve"},
                )
                self.assertEqual(response.status_code, 403)
                self.change_request.refresh_from_db()
                self.assertEqual(self.change_request.status, DueDateChangeRequest.Status.PENDING)
