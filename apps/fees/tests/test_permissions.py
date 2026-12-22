from datetime import date

from django.core.exceptions import PermissionDenied
from django.urls import reverse

from apps.fees.models import DueDateChangeRequest, FeePlan
from apps.fees.services import (
    apply_course_fee_structure_to_admission,
    apply_due_date_revision,
    create_custom_fee_plan_for_admission,
    decide_due_date_change,
    request_due_date_change,
)
from apps.fees.tests.factories import (
    COURSE_FEE,
    GST_RATE,
    FeeTestBase,
    default_components,
    make_user,
)

REASON = "Documented operational reason for the due-date change."


class ServiceRoleMatrixTests(FeeTestBase):
    def setUp(self):
        super().setUp()
        self.admission = self.make_admission()
        self.approved_plan = self.make_approved_plan(admission=self.admission)
        self.installment = self.course_installments(self.approved_plan)[0]

    def test_enrollment_roles_can_create_custom_fee_plans(self):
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

        with self.subTest(role=self.accounts.role), self.assertRaises(PermissionDenied):
            create_custom_fee_plan_for_admission(
                self.make_admission(),
                course_fee=COURSE_FEE,
                gst_rate=GST_RATE,
                components=default_components(),
                actor=self.accounts,
            )

    def test_enrollment_roles_can_apply_course_fee_structure(self):
        structure = self.make_fee_structure()
        for actor in (self.admin, self.management, self.admissions):
            with self.subTest(role=actor.role):
                plan = apply_course_fee_structure_to_admission(
                    self.make_admission(),
                    structure,
                    actor=actor,
                )
                self.assertEqual(plan.status, FeePlan.Status.APPROVED)
                self.assertEqual(plan.source_structure, structure)

        with self.subTest(role=self.accounts.role), self.assertRaises(PermissionDenied):
            apply_course_fee_structure_to_admission(
                self.make_admission(),
                structure,
                actor=self.accounts,
            )

    def test_only_admin_and_management_can_apply_due_date_revisions(self):
        for index, actor in enumerate((self.admin, self.management)):
            installment = self.course_installments(self.approved_plan)[index]
            with self.subTest(role=actor.role):
                revision = apply_due_date_revision(
                    installment,
                    revised_due_date=date(2026, 9, 10 + index),
                    reason=REASON,
                    actor=actor,
                )
                self.assertEqual(revision.revised_by, actor)

        for actor in (self.accounts, self.admissions):
            with self.subTest(role=actor.role), self.assertRaises(PermissionDenied):
                apply_due_date_revision(
                    self.course_installments(self.approved_plan)[3],
                    revised_due_date=date(2026, 9, 20),
                    reason=REASON,
                    actor=actor,
                )

    def test_every_centre_role_can_request_a_due_date_change(self):
        for index, actor in enumerate(
            (self.admin, self.management, self.accounts, self.admissions)
        ):
            installment = self.course_installments(self.approved_plan)[index]
            with self.subTest(role=actor.role):
                change_request = request_due_date_change(
                    installment,
                    proposed_due_date=date(2026, 9, 10 + index),
                    reason=REASON,
                    actor=actor,
                )
                self.assertEqual(change_request.status, DueDateChangeRequest.Status.PENDING)

    def test_only_privileged_roles_can_decide_requests(self):
        for index, actor in enumerate((self.admin, self.management)):
            installment = self.course_installments(self.approved_plan)[index]
            change_request = request_due_date_change(
                installment,
                proposed_due_date=date(2026, 9, 10 + index),
                reason=REASON,
                actor=self.admissions,
            )
            with self.subTest(role=actor.role):
                decided = decide_due_date_change(change_request, approve=False, actor=actor)
                self.assertEqual(decided.decided_by, actor)

        change_request = request_due_date_change(
            self.course_installments(self.approved_plan)[3],
            proposed_due_date=date(2026, 9, 20),
            reason=REASON,
            actor=self.admissions,
        )
        for actor in (self.accounts, self.admissions):
            with self.subTest(role=actor.role), self.assertRaises(PermissionDenied):
                decide_due_date_change(change_request, approve=True, actor=actor)


class ViewAccessMatrixTests(FeeTestBase):
    def setUp(self):
        super().setUp()
        self.plan = self.make_approved_plan()

    def test_each_centre_role_can_view_the_plan_list(self):
        for actor in (self.admin, self.management, self.accounts, self.admissions):
            with self.subTest(role=actor.role):
                self.client.force_login(actor)
                response = self.client.get(reverse("fees:fee_plan_list"))
                self.assertEqual(response.status_code, 200)

    def test_each_centre_role_can_view_a_plan_detail(self):
        for actor in (self.admin, self.management, self.accounts, self.admissions):
            with self.subTest(role=actor.role):
                self.client.force_login(actor)
                response = self.client.get(reverse("fees:fee_plan_detail", args=[self.plan.pk]))
                self.assertEqual(response.status_code, 200)


class CrossCentreScopingTests(FeeTestBase):
    def setUp(self):
        super().setUp()
        self.plan = self.make_approved_plan()
        self.installment = self.course_installments(self.plan)[0]
        self.other_accounts = make_user("other_accounts", role="ACCOUNTS")
        self.other_accounts.centres.add(self.other_centre)

    def test_cross_centre_plan_detail_returns_404(self):
        self.client.force_login(self.other_accounts)

        response = self.client.get(reverse("fees:fee_plan_detail", args=[self.plan.pk]))

        self.assertEqual(response.status_code, 404)

    def test_cross_centre_due_date_form_returns_404(self):
        self.client.force_login(self.other_accounts)

        response = self.client.get(reverse("fees:installment_due_date", args=[self.installment.pk]))

        self.assertEqual(response.status_code, 404)

    def test_accounts_views_empty_foreign_queue_and_cannot_decide(self):
        change_request = DueDateChangeRequest.objects.create(
            installment=self.installment,
            requested_by=self.admissions,
            previous_due_date=self.installment.original_due_date,
            proposed_due_date=date(2026, 8, 15),
            reason=REASON,
        )
        self.client.force_login(self.other_accounts)

        queue_resp = self.client.get(reverse("fees:due_date_request_list"))
        self.assertEqual(queue_resp.status_code, 200)
        self.assertEqual(list(queue_resp.context["due_date_requests"]), [])
        self.assertFalse(queue_resp.context["can_decide"])

        response = self.client.post(
            reverse("fees:due_date_request_decide", args=[change_request.pk]),
            {"decision": "approve"},
        )
        self.assertEqual(response.status_code, 403)
        change_request.refresh_from_db()
        self.assertEqual(change_request.status, DueDateChangeRequest.Status.PENDING)

    def test_delegated_accounts_due_date_approval_is_centre_scoped(self):
        # Same-centre ACCOUNTS user with flag can apply directly and decide requests
        self.accounts.can_approve_due_dates = True
        self.accounts.save(update_fields=["can_approve_due_dates"])

        change_request = DueDateChangeRequest.objects.create(
            installment=self.installment,
            requested_by=self.admissions,
            previous_due_date=self.installment.original_due_date,
            proposed_due_date=date(2026, 8, 15),
            reason=REASON,
        )

        # Same-centre direct apply and queue/decide succeed
        self.client.force_login(self.accounts)
        self.assertEqual(self.client.get(reverse("fees:due_date_request_list")).status_code, 200)
        self.assertContains(
            self.client.get(reverse("fees:due_date_request_list")),
            self.installment.description,
        )
        decide_resp = self.client.post(
            reverse("fees:due_date_request_decide", args=[change_request.pk]),
            {"decision": "approve", "note": "Approved by delegated accounts."},
        )
        self.assertRedirects(decide_resp, reverse("fees:due_date_request_list"))
        change_request.refresh_from_db()
        self.assertEqual(change_request.status, DueDateChangeRequest.Status.APPROVED)

        revision = apply_due_date_revision(
            self.course_installments(self.plan)[1],
            revised_due_date=date(2026, 11, 20),
            reason=REASON,
            actor=self.accounts,
        )
        self.assertEqual(revision.revised_by, self.accounts)

        # Foreign-centre ACCOUNTS user with flag still cannot see or modify this centre's records
        self.other_accounts.can_approve_due_dates = True
        self.other_accounts.save(update_fields=["can_approve_due_dates"])
        other_request = DueDateChangeRequest.objects.create(
            installment=self.course_installments(self.plan)[2],
            requested_by=self.admissions,
            previous_due_date=self.course_installments(self.plan)[2].original_due_date,
            proposed_due_date=date(2027, 2, 15),
            reason=REASON,
        )

        with self.assertRaises(PermissionDenied):
            apply_due_date_revision(
                self.course_installments(self.plan)[2],
                revised_due_date=date(2027, 2, 20),
                reason=REASON,
                actor=self.other_accounts,
            )
        with self.assertRaises(PermissionDenied):
            decide_due_date_change(other_request, approve=True, actor=self.other_accounts)

        self.client.force_login(self.other_accounts)
        queue_resp = self.client.get(reverse("fees:due_date_request_list"))
        self.assertEqual(queue_resp.status_code, 200)
        self.assertEqual(list(queue_resp.context["due_date_requests"]), [])
        self.assertEqual(
            self.client.post(
                reverse("fees:due_date_request_decide", args=[other_request.pk]),
                {"decision": "approve"},
            ).status_code,
            404,
        )
