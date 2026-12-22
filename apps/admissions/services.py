from django.db import transaction
from django.utils import timezone

from apps.academics.models import Course
from apps.admissions.models import Admission
from apps.fees.services import (
    apply_course_fee_structure_to_admission,
    compute_gst_amounts,
    create_custom_fee_plan_for_admission,
    normalize_components,
    validate_components,
)
from apps.students.services import generate_student_id_for_enrollment


def enroll_admission(
    admission,
    user,
    *,
    fee_option: str = "default",
    custom_plan_data: dict | None = None,
):
    """
    Transition admission from ENQUIRED to ENROLLED with one of two fee options:

    - ``"default"``: snapshot the course's active ``FeeStructure`` into an
      approved ``FeePlan``.
    - ``"custom"``: create an immediately approved custom ``FeePlan`` tailored
      to this student from ``custom_plan_data``.
    """
    if fee_option not in ("default", "custom"):
        raise ValueError("Choose either the default course fee plan or a custom fee plan.")
    if admission.status != Admission.Status.ENQUIRED:
        raise ValueError("Only ENQUIRED admissions can be enrolled.")

    with transaction.atomic():
        admission = (
            Admission.objects.select_for_update().select_related("centre").get(pk=admission.pk)
        )
        if admission.status != Admission.Status.ENQUIRED:
            raise ValueError("Only ENQUIRED admissions can be enrolled.")

        if fee_option == "default":
            course = Course.objects.select_related("fee_structure").get(pk=admission.course_id)
            fee_structure = course.fee_structure
            if fee_structure is None or not fee_structure.is_active:
                raise ValueError(
                    f"Cannot enroll student: course {course.code} does not have an active "
                    "fee structure assigned."
                )

            admission.status = Admission.Status.ENROLLED
            admission.enrolled_at = timezone.now()
            admission.enrolled_by = user
            admission.save(update_fields=["status", "enrolled_at", "enrolled_by", "updated_at"])

            generate_student_id_for_enrollment(admission)
            apply_course_fee_structure_to_admission(admission, fee_structure, actor=user)
        else:
            if not isinstance(custom_plan_data, dict):
                raise ValueError("Custom fee plan details are required.")
            for required_key in ("course_fee", "gst_rate", "components"):
                if required_key not in custom_plan_data:
                    raise ValueError("Custom fee plan details are required.")

            _, _, _, total_payable = compute_gst_amounts(
                custom_plan_data["course_fee"],
                custom_plan_data["gst_rate"],
            )
            rows = normalize_components(custom_plan_data["components"])
            validate_components(rows, total_payable)

            admission.status = Admission.Status.ENROLLED
            admission.enrolled_at = timezone.now()
            admission.enrolled_by = user
            admission.save(update_fields=["status", "enrolled_at", "enrolled_by", "updated_at"])

            generate_student_id_for_enrollment(admission)
            create_custom_fee_plan_for_admission(
                admission,
                course_fee=custom_plan_data["course_fee"],
                gst_rate=custom_plan_data["gst_rate"],
                components=rows,
                notes=custom_plan_data.get("notes", ""),
                actor=user,
            )

        return admission
