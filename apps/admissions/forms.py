from typing import Any, ClassVar

from django import forms
from django.core.exceptions import ValidationError

from apps.academics.models import AcademicYear, Batch, Course
from apps.admissions.models import Admission
from apps.centres.models import Centre
from apps.students.models import Student

INPUT_CLASSES = (
    "block w-full rounded-lg border border-slate-300 px-3.5 py-2.5 text-slate-900 "
    "shadow-xs focus:border-indigo-600 focus:outline-none focus:ring-1 "
    "focus:ring-indigo-600 sm:text-sm"
)


def _date_input() -> forms.DateInput:
    """Return a fresh date widget so fields never share a mutable widget."""
    return forms.DateInput(attrs={"class": INPUT_CLASSES, "type": "date"})


def _text_input() -> forms.TextInput:
    return forms.TextInput(attrs={"class": INPUT_CLASSES})


class StudentEnquiryForm(forms.ModelForm):
    """Collect the durable student identity details during an enquiry."""

    class Meta:
        model = Student
        fields = (
            "first_name",
            "last_name",
            "middle_name",
            "date_of_birth",
            "gender",
            "phone",
            "email",
            "address_line1",
            "address_line2",
            "city",
            "state",
            "pincode",
            "guardian_name",
            "guardian_phone",
            "guardian_relation",
        )
        widgets: ClassVar[dict[str, Any]] = {
            "first_name": _text_input(),
            "last_name": _text_input(),
            "middle_name": _text_input(),
            "date_of_birth": _date_input(),
            "gender": forms.Select(attrs={"class": INPUT_CLASSES}),
            "phone": _text_input(),
            "email": forms.EmailInput(attrs={"class": INPUT_CLASSES}),
            "address_line1": _text_input(),
            "address_line2": _text_input(),
            "city": _text_input(),
            "state": _text_input(),
            "pincode": _text_input(),
            "guardian_name": _text_input(),
            "guardian_phone": _text_input(),
            "guardian_relation": _text_input(),
        }

    def clean_phone(self):
        phone = self.cleaned_data.get("phone", "").strip()
        if not phone:
            raise ValidationError("Phone number is required.")
        return phone

    def clean_guardian_phone(self):
        phone = self.cleaned_data.get("guardian_phone", "").strip()
        if not phone:
            raise ValidationError("Guardian phone number is required.")
        return phone


class AdmissionEnquiryForm(forms.ModelForm):
    """Collect the admission placement details for an enquiry."""

    class Meta:
        model = Admission
        fields = ("centre", "course", "batch", "academic_year")
        widgets: ClassVar[dict[str, Any]] = {
            "centre": forms.Select(attrs={"class": INPUT_CLASSES}),
            "course": forms.Select(attrs={"class": INPUT_CLASSES}),
            "batch": forms.Select(attrs={"class": INPUT_CLASSES}),
            "academic_year": forms.Select(attrs={"class": INPUT_CLASSES}),
        }

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        self._user = user
        accessible_centres = (
            user.get_accessible_centres() if user is not None else Centre.objects.none()
        )
        self.fields["centre"].queryset = accessible_centres
        self.fields["course"].queryset = Course.objects.filter(is_active=True).order_by("code")
        self.fields["academic_year"].queryset = AcademicYear.objects.filter(
            is_active=True
        ).order_by("-start_date")
        self.fields["batch"].queryset = (
            Batch.objects.filter(
                is_active=True,
                centre__in=accessible_centres,
                course__is_active=True,
                academic_year__is_active=True,
            )
            .select_related("centre", "course", "academic_year")
            .order_by("-academic_year__start_date", "course__code", "code")
        )
        if (
            user is not None
            and user.primary_centre_id
            and accessible_centres.filter(pk=user.primary_centre_id).exists()
        ):
            self.fields["centre"].initial = user.primary_centre

    def clean_centre(self):
        centre = self.cleaned_data.get("centre")
        if centre is not None:
            if not centre.is_active:
                raise ValidationError("Selected centre is inactive.")
            if self._user is not None and not self._user.can_access_centre(centre):
                raise ValidationError("You do not have access to this centre.")
        return centre

    def clean_course(self):
        course = self.cleaned_data.get("course")
        if course is not None and not course.is_active:
            raise ValidationError("Selected course is inactive.")
        return course

    def clean_academic_year(self):
        academic_year = self.cleaned_data.get("academic_year")
        if academic_year is not None and not academic_year.is_active:
            raise ValidationError("Selected academic year is inactive.")
        return academic_year

    def clean_batch(self):
        batch = self.cleaned_data.get("batch")
        if batch is not None and not batch.is_active:
            raise ValidationError("Selected batch is inactive.")
        return batch

    def clean(self):
        cleaned = super().clean()
        centre = cleaned.get("centre")
        course = cleaned.get("course")
        academic_year = cleaned.get("academic_year")
        batch = cleaned.get("batch")
        if batch is not None:
            if centre is not None and batch.centre_id != centre.pk:
                self.add_error("batch", "Selected batch does not belong to the chosen centre.")
            if course is not None and batch.course_id != course.pk:
                self.add_error("batch", "Selected batch does not belong to the chosen course.")
            if academic_year is not None and batch.academic_year_id != academic_year.pk:
                self.add_error(
                    "batch", "Selected batch does not belong to the chosen academic year."
                )
        return cleaned


class AdmissionEnrollForm(forms.Form):
    """Choose between the course's default fee plan and a custom student fee plan."""

    FEE_OPTION_DEFAULT = "default"
    FEE_OPTION_CUSTOM = "custom"
    FEE_OPTION_CHOICES = (
        (FEE_OPTION_DEFAULT, "Default — Course fee plan"),
        (FEE_OPTION_CUSTOM, "Custom — New fee plan for this student"),
    )

    fee_option = forms.ChoiceField(
        choices=FEE_OPTION_CHOICES,
        initial=FEE_OPTION_DEFAULT,
        widget=forms.RadioSelect,
        label="Fee plan option",
    )
