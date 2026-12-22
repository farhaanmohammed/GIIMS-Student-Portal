from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.db import transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect, render
from django.views import View
from django.views.generic import DetailView, ListView

from apps.admissions.forms import AdmissionEnquiryForm, AdmissionEnrollForm, StudentEnquiryForm
from apps.admissions.models import Admission
from apps.admissions.services import enroll_admission
from apps.core.permissions import CentreAccessRequiredMixin
from apps.fees.forms import (
    CourseInstallmentFormSet,
    CustomStudentFeePlanForm,
    default_installment_initial,
)

ENQUIRY_WRITE_ROLES = ("ADMIN", "MANAGEMENT", "ADMISSIONS")


def _can_write_admissions(user) -> bool:
    """Admissions writes are limited to privileged operational roles."""
    return bool(user.is_superuser or user.role in ENQUIRY_WRITE_ROLES)


class AdmissionListView(LoginRequiredMixin, CentreAccessRequiredMixin, ListView):
    model = Admission
    template_name = "admissions/admission_list.html"
    context_object_name = "admissions"
    paginate_by = 25

    def get_queryset(self):
        accessible_centres = self.request.user.get_accessible_centres()
        qs = (
            Admission.objects.filter(centre__in=accessible_centres)
            .select_related("student", "centre", "course", "batch", "academic_year")
            .order_by("-enquired_at")
        )

        status = self.request.GET.get("status")
        if status in dict(Admission.Status.choices):
            qs = qs.filter(status=status)

        query = self.request.GET.get("q", "").strip()
        if query:
            qs = qs.filter(
                Q(student__first_name__icontains=query)
                | Q(student__last_name__icontains=query)
                | Q(student__student_id__icontains=query)
                | Q(student__phone__icontains=query)
            )
        return qs


class AdmissionDetailView(LoginRequiredMixin, CentreAccessRequiredMixin, DetailView):
    model = Admission
    template_name = "admissions/admission_detail.html"
    context_object_name = "admission"

    def get_queryset(self):
        accessible_centres = self.request.user.get_accessible_centres()
        return (
            Admission.objects.filter(centre__in=accessible_centres)
            .select_related(
                "student",
                "centre",
                "course",
                "course__fee_structure",
                "batch",
                "academic_year",
                "enrolled_by",
            )
            .prefetch_related("fee_plans__source_structure")
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user
        can_record_payment = bool(
            user.is_superuser or getattr(user, "role", None) in ("ADMIN", "MANAGEMENT", "ACCOUNTS")
        )
        net_refundable = None
        if can_record_payment:
            from apps.payments.selectors import net_refundable_amount

            net_refundable = net_refundable_amount(self.object)
        context["can_record_payment"] = can_record_payment
        context["net_refundable"] = net_refundable
        return context


class EnquiryCreateView(LoginRequiredMixin, View):
    """Create a durable Student and its first Admission in one atomic step."""

    template_name = "admissions/enquiry_form.html"

    def _render(self, request, student_form, admission_form):
        return render(
            request,
            self.template_name,
            {"student_form": student_form, "admission_form": admission_form},
        )

    def get(self, request):
        if not _can_write_admissions(request.user):
            messages.error(request, "You do not have permission to create enquiries.")
            return redirect("admissions:admission_list")
        return self._render(
            request,
            StudentEnquiryForm(),
            AdmissionEnquiryForm(user=request.user),
        )

    def post(self, request):
        user = request.user
        if not _can_write_admissions(user):
            messages.error(request, "You do not have permission to create enquiries.")
            return redirect("admissions:admission_list")

        student_form = StudentEnquiryForm(request.POST)
        admission_form = AdmissionEnquiryForm(request.POST, user=user)
        if not (student_form.is_valid() and admission_form.is_valid()):
            return self._render(request, student_form, admission_form)

        with transaction.atomic():
            student = student_form.save()
            admission = admission_form.save(commit=False)
            admission.student = student
            admission.status = Admission.Status.ENQUIRED
            admission.save()

        messages.success(request, "Enquiry created successfully.")
        return redirect("admissions:admission_detail", pk=admission.pk)


class EnrollView(LoginRequiredMixin, View):
    """
    Two-option enrollment screen and transition:
    1) Default — snapshot the course's active FeeStructure.
    2) Custom — create a tailored FeePlan for this student atomically.
    """

    template_name = "admissions/enroll_form.html"

    def _get_admission(self, user, pk):
        return get_object_or_404(
            Admission.objects.select_related(
                "student",
                "centre",
                "course",
                "course__fee_structure",
                "batch",
                "academic_year",
            ).prefetch_related("course__fee_structure__components"),
            pk=pk,
            centre__in=user.get_accessible_centres(),
        )

    def _render(
        self,
        request,
        admission,
        enroll_form,
        custom_form,
        installment_formset,
        *,
        selected_option: str,
    ):
        raw_structure = admission.course.fee_structure
        has_active_structure = raw_structure is not None and raw_structure.is_active
        course_structure = raw_structure if has_active_structure else None
        course_components = (
            list(course_structure.components.order_by("sequence"))
            if course_structure is not None
            else []
        )
        return render(
            request,
            self.template_name,
            {
                "admission": admission,
                "enroll_form": enroll_form,
                "custom_form": custom_form,
                "installment_formset": installment_formset,
                "course_structure": course_structure,
                "course_components": course_components,
                "has_active_course_structure": has_active_structure,
                "selected_option": selected_option,
            },
        )

    def get(self, request, pk):
        admission = self._get_admission(request.user, pk)
        if not _can_write_admissions(request.user):
            messages.error(request, "You do not have permission to enroll students.")
            return redirect("admissions:admission_detail", pk=pk)
        if admission.status != Admission.Status.ENQUIRED:
            messages.error(request, "Only ENQUIRED admissions can be enrolled.")
            return redirect("admissions:admission_detail", pk=pk)

        raw_structure = admission.course.fee_structure
        has_active_structure = raw_structure is not None and raw_structure.is_active
        default_option = (
            AdmissionEnrollForm.FEE_OPTION_DEFAULT
            if has_active_structure
            else AdmissionEnrollForm.FEE_OPTION_CUSTOM
        )
        return self._render(
            request,
            admission,
            AdmissionEnrollForm(initial={"fee_option": default_option}),
            CustomStudentFeePlanForm(),
            CourseInstallmentFormSet(
                prefix="installments",
                initial=default_installment_initial(),
            ),
            selected_option=default_option,
        )

    def post(self, request, pk):
        user = request.user
        admission = self._get_admission(user, pk)
        if not _can_write_admissions(user):
            messages.error(request, "You do not have permission to enroll students.")
            return redirect("admissions:admission_detail", pk=pk)
        if admission.status != Admission.Status.ENQUIRED:
            messages.error(request, "Only ENQUIRED admissions can be enrolled.")
            return redirect("admissions:admission_detail", pk=pk)

        enroll_form = AdmissionEnrollForm(request.POST)
        if not enroll_form.is_valid():
            selected_option = (
                request.POST.get("fee_option") or AdmissionEnrollForm.FEE_OPTION_DEFAULT
            )
            return self._render(
                request,
                admission,
                enroll_form,
                CustomStudentFeePlanForm(),
                CourseInstallmentFormSet(
                    prefix="installments",
                    initial=default_installment_initial(),
                ),
                selected_option=selected_option,
            )

        fee_option = enroll_form.cleaned_data["fee_option"]
        if fee_option == AdmissionEnrollForm.FEE_OPTION_DEFAULT:
            try:
                enroll_admission(admission, user, fee_option="default")
            except ValueError as exc:
                enroll_form.add_error(None, str(exc))
                return self._render(
                    request,
                    admission,
                    enroll_form,
                    CustomStudentFeePlanForm(),
                    CourseInstallmentFormSet(
                        prefix="installments",
                        initial=default_installment_initial(),
                    ),
                    selected_option=AdmissionEnrollForm.FEE_OPTION_DEFAULT,
                )
            messages.success(
                request,
                "Student enrolled successfully. Student ID assigned and course default "
                "fee plan applied.",
            )
            return redirect("admissions:admission_detail", pk=pk)

        custom_form = CustomStudentFeePlanForm(request.POST)
        installment_formset = CourseInstallmentFormSet(request.POST, prefix="installments")
        if not (custom_form.is_valid() and installment_formset.is_valid()):
            return self._render(
                request,
                admission,
                enroll_form,
                custom_form,
                installment_formset,
                selected_option=AdmissionEnrollForm.FEE_OPTION_CUSTOM,
            )

        try:
            enroll_admission(
                admission,
                user,
                fee_option="custom",
                custom_plan_data={
                    "course_fee": custom_form.cleaned_data["course_fee"],
                    "gst_rate": custom_form.cleaned_data["gst_rate"],
                    "notes": custom_form.cleaned_data["notes"],
                    "components": custom_form.components(installment_formset),
                },
            )
        except ValueError as exc:
            custom_form.add_error(None, str(exc))
            return self._render(
                request,
                admission,
                enroll_form,
                custom_form,
                installment_formset,
                selected_option=AdmissionEnrollForm.FEE_OPTION_CUSTOM,
            )

        messages.success(
            request,
            "Student enrolled successfully. Student ID assigned and custom fee plan created.",
        )
        return redirect("admissions:admission_detail", pk=pk)
